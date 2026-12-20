"""
16-Character MS Paint Lineup Master Video & Visual Comparison Sheet Assembler (`lineup_master.py`)

Assembles the 4 parallel 10.0s MS Paint cast lineup segments (`seg1`..`seg4`) into:
1. Seamless `40.000s` (`1200` frames @ `30.0` fps, `1920x1080`, `h264 -crf 16 yuv420p`, `48000` Hz stereo `-14.0 LUFS` / `<= -1.5 dBTP`) master MP4.
2. Companion `Character_Lineup_Comparison_40s.srt` (16 timed character lines across `00:00..00:40`) and `character_roster_16.json`.
3. Two hand-lettered MS Paint visual QA comparison sheets (zero computer fonts):
   - `cast_comparison_40s_contact_sheet.jpg` (`1920x1080` 2x2 grid of `CAST 1`..`CAST 4` with timestamps).
   - `cast_lineup_16_portraits.jpg` (`1920x2420` 4x4 `3x` Nearest-Neighbor close-up portrait grid of all 16 rigs).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .mspaint_canvas import HAND_LETTER_STROKES

FPS = 30
SEG_FRAMES = 300
TOTAL_FRAMES = 1200
SAMPLE_RATE = 48000
SEG_SAMPLES = SAMPLE_RATE * 10
TOTAL_SAMPLES = SAMPLE_RATE * 40

DEFAULT_BUILD_ROOT = Path("/Users/nate/.piq_cache/bls_build_assets/cast_lineup_40s")
DEFAULT_RELEASE_DIR = Path("/Users/nate/Releases/Character_Lineup_Comparison_40s")
GDRIVE_RELEASES_ROOT = Path("/Volumes/G-DRIVE/Releases")
COORDINATOR_BRAIN_DIR = Path("/Users/nate/.gemini/antigravity-cli/brain/72d5d3e3-bcb9-41e9-870e-da3f570d6ced")
WORKER_BRAIN_DIR = Path("/Users/nate/.gemini/antigravity-cli/brain/ebd3153c-579a-4d9e-9d5f-40605f713f49")
HUB_ASSETS_DIR = Path("/Users/nate/ff-progress-hub/assets")

# Extend 1px MS Paint stroke glyphs with digits & punctuation so ZERO cv2.putText computer fonts are ever used
EXTRA_GLYPHS: Dict[str, List[List[Tuple[float, float]]]] = {
    "0": [[(0.5, 0.0), (0.05, 0.25), (0.05, 0.75), (0.5, 1.0), (0.95, 0.75), (0.95, 0.25), (0.5, 0.0)], [(0.2, 0.8), (0.8, 0.2)]],
    "1": [[(0.2, 0.2), (0.5, 0.0), (0.5, 1.0)], [(0.15, 1.0), (0.85, 1.0)]],
    "2": [[(0.1, 0.2), (0.5, 0.0), (0.9, 0.2), (0.9, 0.45), (0.05, 1.0), (0.95, 1.0)]],
    "3": [[(0.1, 0.1), (0.85, 0.05), (0.9, 0.45), (0.35, 0.5), (0.95, 0.6), (0.85, 0.95), (0.1, 0.9)]],
    "4": [[(0.75, 1.0), (0.75, 0.0), (0.05, 0.65), (0.95, 0.65)]],
    "5": [[(0.9, 0.0), (0.1, 0.0), (0.1, 0.45), (0.85, 0.48), (0.9, 0.85), (0.45, 1.0), (0.05, 0.88)]],
    "6": [[(0.85, 0.1), (0.3, 0.0), (0.05, 0.45), (0.1, 0.9), (0.55, 1.0), (0.9, 0.8), (0.85, 0.52), (0.1, 0.52)]],
    "7": [[(0.05, 0.0), (0.95, 0.0), (0.35, 1.0)]],
    "8": [[(0.5, 0.0), (0.1, 0.2), (0.9, 0.75), (0.5, 1.0), (0.1, 0.75), (0.9, 0.2), (0.5, 0.0)]],
    "9": [[(0.9, 0.48), (0.15, 0.48), (0.1, 0.15), (0.5, 0.0), (0.9, 0.2), (0.85, 0.85), (0.3, 1.0)]],
    ":": [[(0.45, 0.25), (0.55, 0.32)], [(0.45, 0.68), (0.55, 0.75)]],
    "-": [[(0.15, 0.5), (0.85, 0.5)]],
    "/": [[(0.15, 0.95), (0.85, 0.05)]],
    "#": [[(0.3, 0.05), (0.25, 0.95)], [(0.75, 0.05), (0.7, 0.95)], [(0.05, 0.35), (0.95, 0.35)], [(0.05, 0.68), (0.95, 0.68)]],
    "[": [[(0.75, 0.0), (0.25, 0.0), (0.25, 1.0), (0.75, 1.0)]],
    "]": [[(0.25, 0.0), (0.75, 0.0), (0.75, 1.0), (0.25, 1.0)]],
    ".": [[(0.45, 0.88), (0.55, 0.98)]],
    "'": [[(0.5, 0.05), (0.42, 0.28)]],
    "&": [[(0.85, 0.95), (0.15, 0.25), (0.45, 0.0), (0.75, 0.2), (0.1, 0.72), (0.45, 1.0), (0.9, 0.65)]],
}

ALL_HAND_STROKES: Dict[str, List[List[Tuple[float, float]]]] = {**HAND_LETTER_STROKES, **EXTRA_GLYPHS}

CANONICAL_CASTS: List[Dict[str, Any]] = [
    {
        "cast_index": 1,
        "seg_id": "seg1",
        "header": "CAST 1 - OUTBACK CRYPTIDS",
        "window_label": "00:00-00:10",
        "start_sec": 0.0,
        "end_sec": 10.0,
        "setting": "Dusty Red-Earth Billabong Clearing at dusk (ochre dirt, eucalyptus silhouettes, tin esky)",
        "characters": [
            {
                "global_index": 1,
                "slot_index": 0,
                "name": "MACKA",
                "x_center": 86,
                "archetype": "Shaggy slate-grey Bush Yowie in cork-string slouch hat & maroon singlet",
                "voice_style": "Deep gravelly baritone",
                "line": "Yeah nah, waterhole's humming again.",
            },
            {
                "global_index": 2,
                "slot_index": 1,
                "name": "SKINK",
                "x_center": 232,
                "archetype": "Turquoise-and-sand thorny devil lizard mutant with brow spikes, uneven yellow eyes & ripped orange hi-vis vest",
                "voice_style": "Raspy quick voice",
                "line": "Told ya not to chuck batteries in it.",
            },
            {
                "global_index": 3,
                "slot_index": 2,
                "name": "WOMBO",
                "x_center": 392,
                "archetype": "Stocky barrel-chested brown wombat bloke in navy shearer singlet with nose Band-Aid & blue tin mug",
                "voice_style": "Slow drawl",
                "line": "Tastes alright if ya boil it twice.",
            },
            {
                "global_index": 4,
                "slot_index": 3,
                "name": "BINNY",
                "x_center": 544,
                "archetype": "Lanky white-and-black bin-chicken ibis mutant with curved dark beak, backwards green servo cap & trackie jacket",
                "voice_style": "Dry croak",
                "line": "Dibsed that floating pie wrapper.",
            },
        ],
    },
    {
        "cast_index": 2,
        "seg_id": "seg2",
        "header": "CAST 2 - ROADHOUSE CREW",
        "window_label": "00:10-00:20",
        "start_sec": 10.0,
        "end_sec": 20.0,
        "setting": "Sun-Baked Highway Servo Diner Counter & Pie Warmer",
        "characters": [
            {
                "global_index": 5,
                "slot_index": 0,
                "name": "STEVO",
                "x_center": 86,
                "archetype": "Sunburnt long-haul truckie with thick horseshoe mo, mullet, speed-dealer sunnies on forehead & blue singlet",
                "voice_style": "Booming bloke voice",
                "line": "Blew two tyres dodging a glowing roo.",
            },
            {
                "global_index": 6,
                "slot_index": 1,
                "name": "SHAZZA",
                "x_center": 232,
                "archetype": "No-nonsense roadhouse fry-cook with tall bleached bun, crooked horn-rim glasses, teal apron & steel tongs",
                "voice_style": "Dry deadpan voice",
                "line": "Sauce is sixty cents extra love.",
            },
            {
                "global_index": 7,
                "slot_index": 2,
                "name": "GRUB",
                "x_center": 392,
                "archetype": "Rotund warty olive-brown cane-toad mechanic in grease-stained red overalls & wrench",
                "voice_style": "Low croaky mutter",
                "line": "Alternator's fulla green ants mate.",
            },
            {
                "global_index": 8,
                "slot_index": 3,
                "name": "FERGO",
                "x_center": 544,
                "archetype": "Lanky sun-bleached surfie drifter with dreads, white zinc nose stripe, huge cosmic pupils & purple tie-dye tee",
                "voice_style": "Spaced-out drawl",
                "line": "The pie warmer just winked at me.",
            },
        ],
    },
    {
        "cast_index": 3,
        "seg_id": "seg3",
        "header": "CAST 3 - SHED INVENTORS",
        "window_label": "00:20-00:30",
        "start_sec": 20.0,
        "end_sec": 30.0,
        "setting": "Corrugated-Tin Backyard Shed with pegboard tools & glowing lawnmower core",
        "characters": [
            {
                "global_index": 9,
                "slot_index": 0,
                "name": "BRUCEY",
                "x_center": 86,
                "archetype": "Grizzled bush welder with bushy beard, brass welding goggles on forehead & leather apron over red flannel",
                "voice_style": "Gritty rumble",
                "line": "Bolted a microwave to the Victa.",
            },
            {
                "global_index": 10,
                "slot_index": 1,
                "name": "ZAPPA",
                "x_center": 232,
                "archetype": "Frazzled white cockatoo-mutant inventor with spiky yellow sulphur crest, cracked spectacles & lab coat",
                "voice_style": "Twitchy nasal voice",
                "line": "Technically it cuts grass yesterday.",
            },
            {
                "global_index": 11,
                "slot_index": 2,
                "name": "CHOOK",
                "x_center": 392,
                "archetype": "Burly square-jawed ex-footy brickie with cauliflower ears, flat-top buzzcut & green-gold hoops jersey",
                "voice_style": "Flat baritone",
                "line": "Long as it chills a six-pack.",
            },
            {
                "global_index": 12,
                "slot_index": 3,
                "name": "TAZZA",
                "x_center": 544,
                "archetype": "Compact scruffy black Tasmanian devil critter with white chest slash, jagged underbite fang & red beanie",
                "voice_style": "Gravelly rasp",
                "line": "Stand back I'm pulling the cord.",
            },
        ],
    },
    {
        "cast_index": 4,
        "seg_id": "seg4",
        "header": "CAST 4 - SHIRE RIVALS",
        "window_label": "00:30-00:40",
        "start_sec": 30.0,
        "end_sec": 40.0,
        "setting": "Suburban Cul-De-Sac Fibro Fence, Wheelie Bin & Gumtree",
        "characters": [
            {
                "global_index": 13,
                "slot_index": 0,
                "name": "NEVILLE",
                "x_center": 86,
                "archetype": "Crusty retired bylaw stickler in khaki safari shirt, sun visor, bushy grey brows & clipboard",
                "voice_style": "Clipped grumpy voice",
                "line": "Your nature strip is levitating.",
            },
            {
                "global_index": 14,
                "slot_index": 1,
                "name": "DOUGIE",
                "x_center": 232,
                "archetype": "Relaxed bearded dad in terry-towelling yellow bucket hat, sky-blue polo & stubbie in hand",
                "voice_style": "Warm slow drawl",
                "line": "Council only mows up to three feet.",
            },
            {
                "global_index": 15,
                "slot_index": 2,
                "name": "KAZZA",
                "x_center": 392,
                "archetype": "Deadpan bush-mystic neighbour with wild auburn frizz, crystal pendant & patchwork poncho",
                "voice_style": "Calm serene monotone",
                "line": "Mercury's parked in your driveway.",
            },
            {
                "global_index": 16,
                "slot_index": 3,
                "name": "SWOOP",
                "x_center": 544,
                "archetype": "Tall bipedal black-and-white magpie ranger in tiny fluorescent council hi-vis vest & amber stare",
                "voice_style": "Metallic Aussie drawl",
                "line": "Permits expired last Tuesday mate.",
            },
        ],
    },
]


def draw_mspaint_label_upscaled(
    target_bgr: np.ndarray,
    text: str,
    x: int,
    y: int,
    scale: int = 2,
    char_w: int = 6,
    char_h: int = 10,
    spacing: int = 2,
    bgr: Tuple[int, int, int] = (244, 244, 238),
    seed: int = 11,
) -> None:
    """Draws 1px freehand MS Paint stroke text on a miniature buffer and upscales via INTER_NEAREST."""
    clean_txt = text.upper().replace("\u2013", "-").replace("\u2014", "-")
    n_chars = max(1, len(clean_txt))
    mini_w = n_chars * (char_w + spacing) + 6
    mini_h = char_h + 6
    patch = np.zeros((mini_h, mini_w), dtype=np.uint8)
    rng = np.random.default_rng(seed=seed)
    cur_x = 2
    for ch in clean_txt:
        strokes = ALL_HAND_STROKES.get(ch)
        if strokes:
            jy = int(rng.integers(-1, 2))
            for st in strokes:
                pts = [
                    (
                        int(round(cur_x + px * char_w + rng.uniform(-0.35, 0.35))),
                        int(round(2 + jy + py * char_h + rng.uniform(-0.35, 0.35))),
                    )
                    for px, py in st
                ]
                for i in range(len(pts) - 1):
                    cv2.line(patch, pts[i], pts[i + 1], 255, thickness=1, lineType=8)
        cur_x += char_w + spacing

    up = cv2.resize(patch, (mini_w * scale, mini_h * scale), interpolation=cv2.INTER_NEAREST)
    h, w = target_bgr.shape[:2]
    y1 = max(0, y)
    x1 = max(0, x)
    y2 = min(h, y + up.shape[0])
    x2 = min(w, x + up.shape[1])
    if y2 <= y1 or x2 <= x1:
        return
    mask = up[(y1 - y) : (y2 - y), (x1 - x) : (x2 - x)] > 0
    roi = target_bgr[y1:y2, x1:x2]
    roi[mask] = bgr


def _format_srt_timestamp(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000.0)))
    hh = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mm = rem // 60_000
    rem %= 60_000
    ss = rem // 1000
    ms = rem % 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{ms:03d}"


def load_and_merge_manifests(build_root: Path) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Merges seg1..seg4 manifests with the canonical 16-character roster."""
    casts_out: List[Dict[str, Any]] = []
    flat_characters: List[Dict[str, Any]] = []

    for cast_spec in CANONICAL_CASTS:
        idx = cast_spec["cast_index"]
        seg_dir = build_root / f"seg{idx}"
        manifest_path = seg_dir / f"seg{idx}_manifest.json"
        mp4_path = seg_dir / f"seg{idx}_10s.mp4"
        png_path = seg_dir / f"seg{idx}_native_640x360.png"
        if not mp4_path.exists() or not png_path.exists() or not manifest_path.exists():
            raise FileNotFoundError(f"Missing segment {idx} deliverables in {seg_dir}")

        raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_chars = (
            raw_manifest.get("characters")
            or raw_manifest.get("cast")
            or raw_manifest.get("speakers")
            or raw_manifest.get("roster")
            or []
        )

        merged_chars: List[Dict[str, Any]] = []
        for slot_i, c_def in enumerate(cast_spec["characters"]):
            m_entry: Dict[str, Any] = {}
            if isinstance(manifest_chars, list):
                for item in manifest_chars:
                    if isinstance(item, dict) and str(item.get("name", "")).upper() == c_def["name"]:
                        m_entry = item
                        break
                if not m_entry and slot_i < len(manifest_chars) and isinstance(manifest_chars[slot_i], dict):
                    m_entry = manifest_chars[slot_i]

            local_start = slot_i * 2.5
            local_end = (slot_i + 1) * 2.5
            global_start = cast_spec["start_sec"] + local_start
            global_end = cast_spec["start_sec"] + local_end
            spoken_end = global_start + 2.35

            line_text = (
                m_entry.get("line")
                or m_entry.get("dialogue")
                or m_entry.get("text")
                or m_entry.get("quote")
                or c_def["line"]
            )
            x_center = int(m_entry.get("x_center") or m_entry.get("x") or c_def["x_center"])

            entry = {
                "global_index": c_def["global_index"],
                "cast_index": idx,
                "cast_header": cast_spec["header"],
                "slot_index": slot_i,
                "name": c_def["name"],
                "x_center": x_center,
                "archetype": c_def["archetype"],
                "voice_style": m_entry.get("voice") or m_entry.get("voice_style") or c_def["voice_style"],
                "line": str(line_text),
                "local_start_sec": round(local_start, 3),
                "local_end_sec": round(local_end, 3),
                "global_start_sec": round(global_start, 3),
                "global_end_sec": round(global_end, 3),
                "srt_end_sec": round(spoken_end, 3),
            }
            merged_chars.append(entry)
            flat_characters.append(entry)

        casts_out.append(
            {
                "cast_index": idx,
                "seg_id": cast_spec["seg_id"],
                "header": raw_manifest.get("header") or cast_spec["header"],
                "window_label": cast_spec["window_label"],
                "start_sec": cast_spec["start_sec"],
                "end_sec": cast_spec["end_sec"],
                "setting": raw_manifest.get("setting") or cast_spec["setting"],
                "mp4_path": str(mp4_path),
                "native_png_path": str(png_path),
                "manifest_path": str(manifest_path),
                "pixel_metrics": raw_manifest.get("pixel_metrics") or raw_manifest.get("metrics") or {},
                "characters": merged_chars,
            }
        )

    roster_doc = {
        "project": "Character_Lineup_Comparison_40s",
        "duration_sec": 40.0,
        "fps": FPS,
        "total_frames": TOTAL_FRAMES,
        "resolution": "1920x1080",
        "native_canvas": "640x360",
        "upscale_factor": 3,
        "cast_count": 4,
        "character_count": 16,
        "casts": casts_out,
        "characters": flat_characters,
    }
    return roster_doc, flat_characters


def write_lineup_srt(flat_characters: List[Dict[str, Any]], out_srt: Path) -> Path:
    """Writes 16 timed SRT captions covering 00:00.000 -> 00:40.000."""
    blocks: List[str] = []
    for idx, ch in enumerate(flat_characters, start=1):
        t0 = _format_srt_timestamp(ch["global_start_sec"])
        t1 = _format_srt_timestamp(ch["global_end_sec"])
        blocks.append(f"{idx}\n{t0} --> {t1}\n[{ch['name']}] {ch['line']}\n")
    out_srt.parent.mkdir(parents=True, exist_ok=True)
    out_srt.write_text("\n".join(blocks), encoding="utf-8")
    return out_srt


def _extract_segment_pcm(mp4_path: Path) -> np.ndarray:
    """Decodes segment audio to exact 10.000s (480,000 stereo frames) float32 PCM @ 48kHz with 5ms micro-fades."""
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", str(mp4_path),
        "-f", "f32le", "-acodec", "pcm_f32le",
        "-ac", "2", "-ar", str(SAMPLE_RATE),
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    pcm = np.frombuffer(res.stdout, dtype=np.float32)
    if pcm.size % 2 != 0:
        pcm = pcm[:-1]
    stereo = pcm.reshape(-1, 2).copy()
    if stereo.shape[0] > SEG_SAMPLES:
        stereo = stereo[:SEG_SAMPLES]
    elif stereo.shape[0] < SEG_SAMPLES:
        pad = np.zeros((SEG_SAMPLES - stereo.shape[0], 2), dtype=np.float32)
        stereo = np.vstack([stereo, pad])

    # Apply 5ms (240-sample) micro-fade at start/end to eliminate any boundary click
    fade_n = 240
    ramp = np.linspace(0.0, 1.0, fade_n, dtype=np.float32)[:, None]
    stereo[:fade_n] *= ramp
    stereo[-fade_n:] *= ramp[::-1]
    return stereo


def _master_40s_audio_wav(seg_mp4s: List[Path], work_dir: Path) -> Path:
    """Concatenates 4x10.0s audio streams and masters to exact -14.0 LUFS / <= -1.5 dBTP @ 48kHz stereo."""
    chunks = [_extract_segment_pcm(p) for p in seg_mp4s]
    full_stereo = np.vstack(chunks)
    assert full_stereo.shape == (TOTAL_SAMPLES, 2), f"Unexpected shape: {full_stereo.shape}"

    raw_f32 = work_dir / "master_40s_raw.f32"
    raw_wav = work_dir / "master_40s_raw.wav"
    norm_wav = work_dir / "master_40s_norm.wav"
    raw_f32.write_bytes(full_stereo.astype(np.float32).tobytes())

    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-i", str(raw_f32),
            "-c:a", "pcm_s24le",
            str(raw_wav),
        ],
        check=True,
    )
    raw_f32.unlink(missing_ok=True)

    # Pass 1: Measure exact EBU R128 / loudnorm JSON stats (TP=-2.0 PCM ceiling so post-AAC peak stays <= -1.5 dBTP)
    p1 = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats",
            "-i", str(raw_wav),
            "-af", "loudnorm=I=-14.0:TP=-2.0:LRA=11.0:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"\{\s*\"input_i\".*?\}", p1.stderr, flags=re.DOTALL)
    if m:
        stats = json.loads(m.group(0))
        af_chain = (
            f"loudnorm=I=-14.0:TP=-2.0:LRA=11.0"
            f":measured_I={stats['input_i']}"
            f":measured_TP={stats['input_tp']}"
            f":measured_LRA={stats['input_lra']}"
            f":measured_thresh={stats['input_thresh']}"
            f":offset={stats['target_offset']}"
            f":linear=true,alimiter=limit=-2.0dB:level=false,aresample={SAMPLE_RATE}"
        )
    else:
        af_chain = f"loudnorm=I=-14.0:TP=-2.0:LRA=11.0,alimiter=limit=-2.0dB:level=false,aresample={SAMPLE_RATE}"

    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(raw_wav),
            "-af", af_chain,
            "-ar", str(SAMPLE_RATE), "-ac", "2",
            "-t", "40.000",
            "-c:a", "pcm_s24le",
            str(norm_wav),
        ],
        check=True,
    )
    raw_wav.unlink(missing_ok=True)
    return norm_wav


def assemble_master_mp4(seg_mp4s: List[Path], out_mp4: Path, work_dir: Path) -> Dict[str, Any]:
    """
    Streams exact 4 x 300 = 1200 frames (snapping each 3x3 Nearest-Neighbor block via center pixel [1::3, 1::3]
    so re-encoded H.264 -crf 16 preserves first-generation integer MS Paint pixel crispness) and muxes -14.0 LUFS audio.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    norm_wav = _master_40s_audio_wav(seg_mp4s, work_dir)

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-pix_fmt", "bgr24",
        "-s", "1920x1080",
        "-r", str(FPS),
        "-i", "-",
        "-i", str(norm_wav),
        "-map", "0:v:0",
        "-map", "1:a:0",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "16",
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-frames:v", str(TOTAL_FRAMES),
        "-c:a", "aac",
        "-b:a", "192k",
        "-ar", str(SAMPLE_RATE),
        "-ac", "2",
        "-t", "40.000",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None

    written_frames = 0
    per_seg_counts: List[int] = []
    for mp4_p in seg_mp4s:
        cap = cv2.VideoCapture(str(mp4_p))
        seg_frames_read = 0
        last_clean: Optional[np.ndarray] = None
        while seg_frames_read < SEG_FRAMES:
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            if frame.shape[0] == 1080 and frame.shape[1] == 1920:
                native = frame[1::3, 1::3]
            elif frame.shape[0] == 360 and frame.shape[1] == 640:
                native = frame
            else:
                native = cv2.resize(frame, (640, 360), interpolation=cv2.INTER_NEAREST)
            clean_1080 = cv2.resize(native, (1920, 1080), interpolation=cv2.INTER_NEAREST)
            proc.stdin.write(clean_1080.tobytes())
            last_clean = clean_1080
            seg_frames_read += 1
            written_frames += 1
        cap.release()
        if last_clean is None:
            raise RuntimeError(f"Failed to decode any frames from {mp4_p}")
        while seg_frames_read < SEG_FRAMES:
            proc.stdin.write(last_clean.tobytes())
            seg_frames_read += 1
            written_frames += 1
        per_seg_counts.append(seg_frames_read)

    proc.stdin.close()
    rc = proc.wait()
    norm_wav.unlink(missing_ok=True)
    if rc != 0:
        raise RuntimeError(f"FFmpeg master encode exited with code {rc}")

    # Probe final duration, streams, and integrated loudness
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,width,height,r_frame_rate,nb_frames,sample_rate,channels",
            "-of", "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    probe_json = json.loads(probe.stdout)

    ebur = subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats",
            "-i", str(out_mp4),
            "-af", "ebur128=peak=true",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    i_matches = re.findall(r"I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", ebur.stderr)
    tp_matches = re.findall(r"Peak:\s*(-?\d+(?:\.\d+)?)\s*dBFS", ebur.stderr)
    integrated_lufs = float(i_matches[-1]) if i_matches else None
    true_peak_dbtp = float(tp_matches[-1]) if tp_matches else None

    return {
        "master_mp4": str(out_mp4),
        "written_frames": written_frames,
        "per_seg_counts": per_seg_counts,
        "ffprobe": probe_json,
        "integrated_lufs": integrated_lufs,
        "true_peak_dbtp": true_peak_dbtp,
    }


def build_cast_comparison_contact_sheet(casts: List[Dict[str, Any]], out_jpg: Path) -> Path:
    """
    Builds a crisp 1920x1080 2x2 MS Paint contact sheet of CAST 1..CAST 4 with hand-lettered
    timestamps (`00:00-00:10`..`00:30-00:40`) in a dedicated top bar so zero artwork or nameplates clip.
    """
    tiles: List[np.ndarray] = []
    for idx, cast in enumerate(casts[:4]):
        native = cv2.imread(cast["native_png_path"], cv2.IMREAD_COLOR)
        if native is None:
            raise FileNotFoundError(f"Could not read native PNG: {cast['native_png_path']}")
        if native.shape[:2] != (360, 640):
            native = cv2.resize(native, (640, 360), interpolation=cv2.INTER_NEAREST)

        tile = np.full((540, 960, 3), (22, 20, 18), dtype=np.uint8)
        # Top MS Paint plaque strip (y=4..34)
        cv2.rectangle(tile, (6, 4), (953, 34), (38, 44, 52), thickness=-1, lineType=8)
        cv2.rectangle(tile, (6, 4), (953, 34), (0, 0, 0), thickness=2, lineType=8)

        banner_left = f"{cast['header']}"
        banner_right = f"[{cast['window_label']}]"
        draw_mspaint_label_upscaled(
            tile, banner_left, x=18, y=7, scale=2, char_w=5, char_h=9, spacing=2, bgr=(88, 214, 248), seed=100 + idx
        )
        right_w = (len(banner_right) * 7 + 6) * 2
        draw_mspaint_label_upscaled(
            tile, banner_right, x=946 - right_w, y=7, scale=2, char_w=5, char_h=9, spacing=2, bgr=(242, 242, 236), seed=200 + idx
        )

        # Upscale 640x360 -> 1920x1080 with 3x INTER_NEAREST, then fit full uncropped frame into 888x500 (y=36..536)
        up_1080 = cv2.resize(native, (1920, 1080), interpolation=cv2.INTER_NEAREST)
        fitted = cv2.resize(up_1080, (888, 500), interpolation=cv2.INTER_NEAREST)
        x0 = (960 - 888) // 2
        y0 = 36
        tile[y0 : y0 + 500, x0 : x0 + 888] = fitted
        cv2.rectangle(tile, (x0 - 2, y0 - 2), (x0 + 889, y0 + 501), (0, 0, 0), thickness=2, lineType=8)
        cv2.rectangle(tile, (0, 0), (959, 539), (0, 0, 0), thickness=3, lineType=8)
        tiles.append(tile)

    grid = np.vstack([np.hstack([tiles[0], tiles[1]]), np.hstack([tiles[2], tiles[3]])])
    assert grid.shape == (1080, 1920, 3)
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_jpg), grid, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    return out_jpg


def _pick_speaking_native_frame(mp4_path: Path, slot_index: int, fallback_native: np.ndarray) -> np.ndarray:
    """
    Samples a speaking frame mid-turn for `slot_index` from `segN_10s.mp4` (recovering 640x360 via [1::3, 1::3])
    or uses `fallback_native` so every character portrait shows an active, open-eyed rig.
    """
    # Sample around 0.65s into each 2.5s character slot (avoiding periodic blinks)
    target_frame = slot_index * 75 + 20
    cap = cv2.VideoCapture(str(mp4_path))
    cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
    ok, frame = cap.read()
    cap.release()
    if ok and frame is not None and frame.shape[:2] == (1080, 1920):
        return frame[1::3, 1::3].copy()
    return fallback_native


def build_16_portraits_sheet(casts: List[Dict[str, Any]], out_jpg: Path) -> Path:
    """
    Builds a clean 4x4 portrait comparison grid (`1920x2920`) using exact 3x INTER_NEAREST upscaling
    from native 640x360 pixels (`y=26..242`) so every character's head, headwear, eyes, mouth, chest rig, and props show cleanly.
    """
    sheet_w = 1920
    header_h = 76
    row_h = 712
    sheet_h = header_h + 4 * row_h
    canvas = np.full((sheet_h, sheet_w, 3), (26, 24, 22), dtype=np.uint8)

    # Top title plaque
    cv2.rectangle(canvas, (12, 10), (sheet_w - 13, header_h - 10), (42, 48, 58), thickness=-1, lineType=8)
    cv2.rectangle(canvas, (12, 10), (sheet_w - 13, header_h - 10), (0, 0, 0), thickness=3, lineType=8)
    draw_mspaint_label_upscaled(
        canvas,
        "16-CHARACTER MS PAINT RIG LINEUP - 4 CASTS [3X NATIVE PIXELS]",
        x=32,
        y=22,
        scale=3,
        char_w=5,
        char_h=9,
        spacing=2,
        bgr=(88, 214, 248),
        seed=77,
    )

    # Slot crop geometry on 640x360: 148px wide x 216px tall (y=26..242) -> exact 3x Nearest-Neighbor = 444 x 648
    crop_w = 148
    crop_h = 216
    up_w = crop_w * 3  # 444
    up_h = crop_h * 3  # 648
    col_stride = 474
    left_margin = (sheet_w - (3 * col_stride + up_w)) // 2

    # Natural slot bounds to prevent neighbor shoulder bleed
    default_slot_x0 = [12, 158, 318, 470]

    for r_idx, cast in enumerate(casts[:4]):
        native_png = cv2.imread(cast["native_png_path"], cv2.IMREAD_COLOR)
        if native_png is None:
            raise FileNotFoundError(cast["native_png_path"])
        if native_png.shape[:2] != (360, 640):
            native_png = cv2.resize(native_png, (640, 360), interpolation=cv2.INTER_NEAREST)

        for c_idx, ch in enumerate(cast["characters"][:4]):
            # Crop directly from lossless native_png (zero H.264 loss!)
            cx = int(ch.get("x_center") or [86, 232, 392, 544][c_idx])
            if abs(cx - [86, 232, 392, 544][c_idx]) <= 10:
                x0 = default_slot_x0[c_idx]
            else:
                x0 = max(2, min(638 - crop_w, cx - crop_w // 2))
            y0 = 26  # right below y=6..24 cast header plaque, capturing tall crests/hats down to y=198 chest/props

            crop_native = native_png[y0 : y0 + crop_h, x0 : x0 + crop_w]
            portrait_3x = cv2.resize(crop_native, (up_w, up_h), interpolation=cv2.INTER_NEAREST)

            px = left_margin + c_idx * col_stride
            py = header_h + r_idx * row_h + 6

            # Portrait border + image
            cv2.rectangle(canvas, (px - 3, py - 3), (px + up_w + 2, py + up_h + 48), (0, 0, 0), thickness=-1, lineType=8)
            canvas[py : py + up_h, px : px + up_w] = portrait_3x

            # Hand-lettered nameplate plaque beneath portrait
            plaque_y0 = py + up_h + 3
            plaque_y1 = py + up_h + 45
            cv2.rectangle(canvas, (px, plaque_y0), (px + up_w - 1, plaque_y1), (40, 44, 52), thickness=-1, lineType=8)
            cv2.rectangle(canvas, (px, plaque_y0), (px + up_w - 1, plaque_y1), (64, 198, 244), thickness=2, lineType=8)

            label_txt = f"#{ch['global_index']:02d} {ch['name']} - CAST {cast['cast_index']}"
            draw_mspaint_label_upscaled(
                canvas,
                label_txt,
                x=px + 12,
                y=plaque_y0 + 8,
                scale=2,
                char_w=5,
                char_h=9,
                spacing=2,
                bgr=(246, 246, 240),
                seed=500 + ch["global_index"],
            )

    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(out_jpg), canvas, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    return out_jpg


def stage_outputs(
    release_dir: Path,
    contact_jpg: Path,
    portraits_jpg: Path,
) -> Dict[str, Any]:
    """Copies visual sheets and release bundle to writable target locations inside sandbox."""
    staged_sheets: List[str] = [str(contact_jpg), str(portraits_jpg)]

    for extra_dir in [COORDINATOR_BRAIN_DIR, WORKER_BRAIN_DIR, HUB_ASSETS_DIR]:
        if extra_dir.exists() and os.access(str(extra_dir), os.W_OK):
            for src in (contact_jpg, portraits_jpg):
                dst = extra_dir / src.name
                if dst.resolve() != src.resolve():
                    shutil.copy2(src, dst)
                    staged_sheets.append(str(dst))

    gdrive_copied = False
    gdrive_target = GDRIVE_RELEASES_ROOT / release_dir.name
    if GDRIVE_RELEASES_ROOT.exists() and os.access(str(GDRIVE_RELEASES_ROOT), os.W_OK):
        shutil.copytree(release_dir, gdrive_target, dirs_exist_ok=True)
        gdrive_copied = True

    return {
        "staged_sheets": staged_sheets,
        "gdrive_writable": bool(GDRIVE_RELEASES_ROOT.exists() and os.access(str(GDRIVE_RELEASES_ROOT), os.W_OK)),
        "gdrive_copied": gdrive_copied,
        "gdrive_target": str(gdrive_target) if gdrive_copied else None,
        "coordinator_brain_writable": bool(COORDINATOR_BRAIN_DIR.exists() and os.access(str(COORDINATOR_BRAIN_DIR), os.W_OK)),
    }


def run_assembly(
    build_root: Path = DEFAULT_BUILD_ROOT,
    release_dir: Path = DEFAULT_RELEASE_DIR,
) -> Dict[str, Any]:
    release_dir.mkdir(parents=True, exist_ok=True)
    roster_doc, flat_characters = load_and_merge_manifests(build_root)

    roster_json_path = release_dir / "character_roster_16.json"
    roster_json_path.write_text(json.dumps(roster_doc, indent=2), encoding="utf-8")

    srt_path = write_lineup_srt(flat_characters, release_dir / "Character_Lineup_Comparison_40s.srt")

    seg_mp4s = [Path(c["mp4_path"]) for c in roster_doc["casts"]]
    master_mp4_path = release_dir / "Character_Lineup_Comparison_40s.mp4"
    encode_info = assemble_master_mp4(seg_mp4s, master_mp4_path, build_root / "_master_tmp")

    contact_jpg = build_cast_comparison_contact_sheet(
        roster_doc["casts"],
        release_dir / "cast_comparison_40s_contact_sheet.jpg",
    )
    portraits_jpg = build_16_portraits_sheet(
        roster_doc["casts"],
        release_dir / "cast_lineup_16_portraits.jpg",
    )

    staging_info = stage_outputs(release_dir, contact_jpg, portraits_jpg)

    receipt = {
        "status": "ok",
        "master_mp4": str(master_mp4_path),
        "srt_path": str(srt_path),
        "roster_json": str(roster_json_path),
        "contact_sheet_jpg": str(contact_jpg),
        "portraits_sheet_jpg": str(portraits_jpg),
        "written_frames": encode_info["written_frames"],
        "integrated_lufs": encode_info["integrated_lufs"],
        "true_peak_dbtp": encode_info["true_peak_dbtp"],
        "ffprobe": encode_info["ffprobe"],
        "staging": staging_info,
    }
    (build_root / "master_assembly_receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description="Assemble 40s 16-Character MS Paint Comparison Video")
    parser.add_argument("--build-root", type=Path, default=DEFAULT_BUILD_ROOT)
    parser.add_argument("--release-dir", type=Path, default=DEFAULT_RELEASE_DIR)
    args = parser.parse_args()
    receipt = run_assembly(build_root=args.build_root, release_dir=args.release_dir)
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
