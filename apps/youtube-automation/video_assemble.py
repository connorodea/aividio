#!/usr/bin/env python3
"""
video_assemble — ffmpeg-based assembly of the final mp4.

Architecture (all visual + audio compositing happens in ffmpeg, not per-frame
Python — the previous Movis compositor ran at ~2.5 fps and a full 25-min video
took ~5 hours, so the render was never finishing):

  Pre-render (fast, one short ffmpeg call each):
    - Per-chapter B-roll segments with Ken Burns zoompan (or solid palette
      clips with --dummy-broll). Consecutive segments are crossfaded later.
    - End-card PNG via ImageMagick.

  Assemble (two ffmpeg passes over the full timeline):
    1. xfade-concat all B-roll segments               -> body.mp4 (video only)
    2. screen-blend the looped light-leak overlay onto the body, crossfade into
       the faded end card, add film grain + vignette, and mix narration with a
       sidechain-ducked music bed                      -> final.mp4

Why this design:
  - ffmpeg's xfade / blend / amix are SIMD/threaded and run many times faster
    than frame-by-frame Python compositing, so a full-length video renders in
    minutes instead of hours.
  - Crossfades use the xfade filter; the light leak uses blend=screen with
    all_opacity; audio is a single amix pass (normalize=0 keeps narration hot).
  - The filtergraph is built with ffmpeg-python (a thin wrapper that emits the
    same ffmpeg invocation) so the graph stays readable; the single-clip
    pre-renders stay as raw ffmpeg calls where literal filter strings are clearer.

Inputs:
  voice_mp3       — voiceovers/<slug>/<base>.mp3 from voice_gen.py
  --timing        — voiceovers/<slug>/<base>.timing.json
  --config        — channels/<slug>/config.yml

Flags:
  --dummy-broll   — solid palette clips instead of Pexels fetches (offline)
  --no-overlays   — disable light-leak overlay
  --no-music      — disable music bed
  --music PATH    — explicit music file (default: assets/music/<mood>/ → fallback assets/music/)
  --seed N        — deterministic asset picks
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import ffmpeg
import yaml
from env_utils import load_dotenv_safe

import thumbnail_gen  # shared text-contrast rule for the end card

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
MAGICK = shutil.which("magick") or shutil.which("convert") or "magick"
ROOT = Path(__file__).parent

PEXELS_HEADERS = {"User-Agent": "YoutubeAutomation/1.0"}

W, H = 1920, 1080
FPS = 30
XFADE_S = 1.5           # crossfade between B-roll segments (gentle, contemplative)
END_CARD_FADE_S = 1.0   # crossfade into end card
ZOOM_TARGET = 1.18      # subtle Ken Burns
# Supersample factor for Ken Burns. zoompan truncates its pan x/y to whole
# INPUT pixels each frame, so as the zoom ramps, the crop centre snaps by ±1px
# unevenly → the image visibly shakes. Working at SUPERSAMPLE× the output makes
# each 1px step a sub-pixel fraction once downscaled, so the motion glides. 4×
# (output 1920×1080 → work at 7680×4320) measured 0 jitter vs 15/39 frames at 2×.
KB_SUPERSAMPLE = 4
LEAK_ALPHA = 0.30           # light-leak pre-blend alpha
LEAK_SCREEN_OPACITY = 0.12  # faint light-leak accent (NOT a full-frame color wash)
FILM_MATTE_OPACITY = 0.14   # vintage film-grain/VHS texture screen-blended over the body
TRANSITION_S = 0.5          # transition-flash clip length (the AIVIDIO clips are 0.5s)
TRANSITION_OPACITY = 0.40   # subtle section-cut accent, not a harsh white pop
MUSIC_LEVEL = 0.32          # music bed base level (kept audible under a gentle duck)
# Cinematic grade — filmic and slightly desaturated (boosted saturation read as
# "stock video"), midtones deepened, with a subtle teal-shadow/warm-highlight split.
GRADE_CONTRAST = 1.06
GRADE_SATURATION = 0.92
GRADE_GAMMA = 0.97
GRAIN_STRENGTH = 3
# Crossfades between B-roll segments — gentle dissolves only (the directional
# slide wipes read as cheap/amateur for contemplative content).
XFADE_TRANSITIONS = ["fade", "dissolve"]


# ---------------------------------------------------------------------------
# Pexels
# ---------------------------------------------------------------------------


def pexels_search(query: str, api_key: str, orientation: str = "landscape",
                  exclude: set | None = None) -> str | None:
    """Return a download link for ``query`` — the best file of the first result
    whose link isn't in ``exclude`` (so the same clip isn't reused for two
    different beats in one video). Falls back to None if nothing usable."""
    exclude = exclude or set()
    url = "https://api.pexels.com/videos/search?" + urllib.parse.urlencode(
        {"query": query, "per_page": 8, "orientation": orientation, "size": "medium"}
    )
    req = urllib.request.Request(url, headers={"Authorization": api_key, **PEXELS_HEADERS})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.load(r)
        for v in data.get("videos", []):
            files = sorted(
                (f for f in v.get("video_files", []) if f.get("width", 0) >= 1280),
                key=lambda f: f.get("width", 0),
                reverse=True,
            )
            for f in files:
                if f.get("quality") in ("hd", "sd"):
                    link = f.get("link")
                    if link and link not in exclude:
                        return link
                    break  # this video's best file is excluded → try the next result
    except Exception as e:
        print(f"    pexels error for {query!r}: {e}")
    return None


def fetch_url(url: str, dst: Path) -> None:
    req = urllib.request.Request(url, headers=PEXELS_HEADERS)
    with urllib.request.urlopen(req, timeout=180) as r, open(dst, "wb") as f:
        shutil.copyfileobj(r, f)


# ---------------------------------------------------------------------------
# ffmpeg helpers
# ---------------------------------------------------------------------------


def ff(*args) -> None:
    """Run a raw ffmpeg command (used for single-clip pre-renders whose filter
    expressions — zoompan, noise — are clearer as literal strings)."""
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", *args]
    try:
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError:
        debug = [FFMPEG, "-y", "-hide_banner", "-loglevel", "warning", *args]
        proc = subprocess.run(debug, capture_output=True, text=True)
        print("FFMPEG STDERR:\n" + (proc.stderr or "(empty)"), file=sys.stderr)
        raise


def run_ff(out_node) -> None:
    """Run an ffmpeg-python output node, surfacing ffmpeg stderr on failure."""
    try:
        (
            out_node
            .global_args("-hide_banner", "-loglevel", "error")
            .overwrite_output()
            .run(capture_stdout=True, capture_stderr=True)
        )
    except ffmpeg.Error as e:
        msg = e.stderr.decode("utf-8", "replace") if e.stderr else "(no stderr)"
        print("FFMPEG STDERR:\n" + msg, file=sys.stderr)
        raise


def probe_duration(path: Path) -> float:
    try:
        info = ffmpeg.probe(str(path))
        return float(info["format"]["duration"])
    except (ffmpeg.Error, KeyError, ValueError, TypeError):
        return 0.0


def render_color_clip(hex_color: str, duration: float, out: Path) -> None:
    rgb = hex_color.lstrip("#")
    ff(
        "-f", "lavfi",
        "-i", f"color=c=0x{rgb}:s={W}x{H}:d={duration:.2f}:r={FPS}",
        "-vf", "noise=alls=4:allf=t",
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-preset", "veryfast", "-crf", "22",
        str(out),
    )


def render_ken_burns(clip_in: Path, duration: float, out: Path, zoom_in: bool = True) -> None:
    frames = max(int(duration * FPS), 30)
    if zoom_in:
        zexpr = f"min(zoom+{(ZOOM_TARGET-1.0)/frames:.6f},{ZOOM_TARGET})"
    else:
        zexpr = f"if(eq(on,1),{ZOOM_TARGET},max(zoom-{(ZOOM_TARGET-1.0)/frames:.6f},1.0))"
    ss = KB_SUPERSAMPLE
    vf = (
        # Supersample WAY up first (lanczos) so zoompan's integer pan steps are
        # sub-pixel at output scale — this is what removes the shake.
        f"scale={W*ss}:{H*ss}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={W*ss}:{H*ss},"
        f"zoompan=z='{zexpr}':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"s={W}x{H}:fps={FPS},"
        f"setsar=1"
    )
    ff(
        "-i", str(clip_in),
        "-vf", vf,
        "-t", f"{duration:.3f}",
        "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-preset", "veryfast", "-crf", "22",
        "-r", str(FPS),
        str(out),
    )


# ---------------------------------------------------------------------------
# End card (ImageMagick → PNG)
# ---------------------------------------------------------------------------


def find_font() -> Path:
    fonts = ROOT / "assets" / "fonts"
    for name in ("Inter-Bold.ttf", "Montserrat-Bold.ttf", "Inter-Regular.ttf"):
        p = fonts / name
        if p.exists():
            return p
    return Path("/System/Library/Fonts/Helvetica.ttc")


def render_end_card_png(text: str, subtitle: str, palette: list[str], out_png: Path) -> None:
    bg = palette[0] if palette else "#0a0a14"
    # palette[-1] is not necessarily readable: a channel whose palette is
    # entirely dark (jung-wisdom's lightest entry is #5a4a3a) rendered dark
    # brown on near-black. thumbnail_gen owns the contrast rule and is tested;
    # sharing it keeps the two renderers from disagreeing about legibility.
    accent = thumbnail_gen.text_color(palette)
    font = find_font()
    subprocess.run(
        [
            MAGICK,
            "-size", f"{W}x{H}", f"xc:{bg}",
            "(", "-size", f"{W}x{H}",
                 "radial-gradient:rgba(255,255,255,0.10)-rgba(0,0,0,0)", ")",
            "-compose", "over", "-composite",
            "-font", str(font), "-pointsize", "60",
            "-fill", accent, "-gravity", "center",
            "-annotate", "+0-40", text,
            "-pointsize", "28",
            "-fill", "rgba(255,255,255,0.55)",
            "-annotate", "+0+50", subtitle,
            str(out_png),
        ],
        check=True,
    )


# ---------------------------------------------------------------------------
# Asset pickers
# ---------------------------------------------------------------------------


def pick_music(channel: dict, override: Path | None) -> Path | None:
    if override:
        return override if override.exists() else None
    mood = (channel.get("visuals", {}).get("music_bed", {}) or {}).get("mood")
    cands: list[Path] = []
    if mood:
        d = ROOT / "assets" / "music" / mood
        if d.exists():
            cands += sorted(d.glob("*.mp3"))
    if not cands:
        cands += sorted((ROOT / "assets" / "music").glob("*.mp3"))
    return cands[0] if cands else None


def pick_overlay(category: str) -> Path | None:
    d = ROOT / "assets" / "overlays" / category
    files = sorted(d.glob("*.mp4")) if d.exists() else []
    return random.choice(files) if files else None


def pick_transitions(n: int) -> list[Path]:
    """Pick ``n`` transition clips (cycling the pool for variety), or [] if none."""
    d = ROOT / "assets" / "overlays" / "transitions"
    files = sorted(d.glob("*.mp4")) if d.exists() else []
    if not files or n <= 0:
        return []
    random.shuffle(files)
    return [files[i % len(files)] for i in range(n)]


# ---------------------------------------------------------------------------
# B-roll segment pre-render
# ---------------------------------------------------------------------------


def segment_count(duration_s: float, scene_len: float) -> int:
    """B-roll segment count for a chapter — the single source so render and
    chapter_boundary_indices can't drift (broll_plan.segment_count mirrors it)."""
    return max(int(duration_s // scene_len), 1)


def cue_for_segment(cues: list[str], k: int, n: int) -> str:
    """Map segment ``k`` (of ``n``, in order) to a cue, stepping THROUGH the
    ordered cues in narration order.

    Replaces the old ``cues[k % len]`` which replayed the first cues mid-chapter
    with no relation to what's being said. With one cue per segment (the
    broll_plan output) this is 1:1; with fewer cues each is held for a stretch,
    still in order; with more cues they're sampled evenly.
    """
    if not cues:
        return ""
    if n <= 1 or len(cues) == 1:
        return cues[0]
    idx = round(k * (len(cues) - 1) / (n - 1))
    return cues[min(idx, len(cues) - 1)]


def render_broll_segments(
    timing: dict,
    palette: list[str],
    scene_len: float,
    narration_dur: float,
    cache_dir: Path,
    workdir: Path,
    dummy_broll: bool,
    pexels_key: str | None,
) -> list[tuple[Path, float]]:
    """Pre-render every B-roll segment with Ken Burns.

    Returns a list of (segment_path, display_duration) tuples. Segments are
    sized so the xfade-concatenated body spans the full narration: the audio is
    the source of truth and must never be truncated. Because every crossfade
    (including across chapter boundaries) removes XFADE_S from the timeline, we
    solve sum(per) - (N-1)*XFADE_S == narration_dur and distribute the segment
    lengths proportionally to each chapter's share of the runtime.
    """
    chapters = timing["chapters"]
    plan = [(ci, segment_count(ch["duration_s"], scene_len)) for ci, ch in enumerate(chapters)]
    n_total = sum(n for _, n in plan)
    chapters_dur = sum(ch["duration_s"] for ch in chapters) or 1.0
    target = narration_dur if narration_dur > 0 else chapters_dur
    total_render = target + (n_total - 1) * XFADE_S  # so body == target after xfades

    segments: list[tuple[Path, float]] = []
    used_urls: set[str] = set()   # avoid reusing the same Pexels clip across beats

    for ci, n in plan:
        ch = chapters[ci]
        per = (ch["duration_s"] / chapters_dur) * total_render / n
        cues = ch.get("broll_cues") or [f"abstract {palette[ci % len(palette)]}"]

        for k in range(n):
            cue = cue_for_segment(cues, k, n)
            seg_path = workdir / f"ch{ci:02d}_seg{k:02d}.mp4"
            print(f"  ch{ci} seg{k+1}/{n}  ({per:.1f}s)  cue={cue!r}")

            if dummy_broll:
                color = palette[(ci + k) % len(palette)]
                render_color_clip(color, per, seg_path)
            else:
                cache_key = hashlib.sha1(cue.encode()).hexdigest()[:12]
                cached = cache_dir / f"{cache_key}.mp4"
                if not cached.exists() and pexels_key:
                    url = pexels_search(cue, pexels_key, exclude=used_urls)
                    if url:
                        used_urls.add(url)
                        fetch_url(url, cached)
                if cached.exists():
                    render_ken_burns(cached, per, seg_path, zoom_in=(k % 2 == 0))
                else:
                    print("    pexels miss → palette fallback")
                    render_color_clip(palette[ci % len(palette)], per, seg_path)

            segments.append((seg_path, per))

    return segments


# ---------------------------------------------------------------------------
# ffmpeg assembly
# ---------------------------------------------------------------------------


def _norm(stream):
    """Pixel-format / SAR / fps / timebase normalization shared by xfade inputs.

    xfade requires every input to share a timebase, and decoded h264 reports an
    odd one (e.g. 1/15360) that mismatches image/lavfi 1/30 — so pin it here.
    """
    return (
        stream
        .filter("format", "yuv420p")
        .filter("setsar", 1)
        .filter("fps", FPS)
        .filter("settb", f"1/{FPS}")
    )


def build_body(segments: list[tuple[Path, float]], workdir: Path,
               durations: list[float] | None = None) -> tuple[Path, float]:
    """Pass 1: crossfade-concat all B-roll segments into a single video-only body.

    ``durations`` (probed segment lengths) may be passed in to avoid re-probing
    every segment file; xfade_offsets needs the same values, so the caller probes
    once and shares them. Returns (body_path, body_duration_s).
    """
    out = workdir / "body.mp4"
    streams = [_norm(ffmpeg.input(str(p)).video) for p, _ in segments]

    if len(streams) == 1:
        v = streams[0]
    else:
        durs = durations if durations is not None else [probe_duration(p) for p, _ in segments]
        v = streams[0]
        cum = durs[0]
        for j in range(1, len(streams)):
            offset = max(cum - XFADE_S, 0.0)
            transition = XFADE_TRANSITIONS[(j - 1) % len(XFADE_TRANSITIONS)]
            v = ffmpeg.filter(
                [v, streams[j]], "xfade",
                transition=transition, duration=XFADE_S, offset=round(offset, 3),
            )
            cum += durs[j] - XFADE_S

    run_ff(ffmpeg.output(
        v, str(out),
        vcodec="libx264", preset="veryfast", crf=20, r=FPS, **{"an": None},
    ))
    return out, probe_duration(out)


def xfade_offsets(durations: list[float]) -> list[float]:
    """Timeline start offset of each segment in the xfade-concatenated body.

    Mirrors build_body's geometry: segment 0 starts at 0; each later segment
    overlaps the running timeline by XFADE_S. Used to locate chapter cuts so
    transition flashes land on them.
    """
    if not durations:
        return []
    offsets = [0.0]
    cum = durations[0]
    for d in durations[1:]:
        offsets.append(max(cum - XFADE_S, 0.0))
        cum += d - XFADE_S
    return offsets


def chapter_boundary_indices(timing: dict, scene_len: float) -> list[int]:
    """Flat segment indices that begin a new chapter (excludes the first chapter).

    Matches render_broll_segments' per-chapter segment count so the indices line
    up with the flat `segments` list.
    """
    counts = [segment_count(ch["duration_s"], scene_len) for ch in timing.get("chapters", [])]
    idx, cum = [], 0
    for n in counts[:-1]:
        cum += n
        idx.append(cum)
    return idx


def apply_transitions(body: Path, body_dur: float,
                      placements: list[tuple[Path, float]], workdir: Path) -> Path:
    """Screen-blend a short transition flash onto the body at each placement.

    `placements` is a list of (clip, center_time_s). Each clip is padded with
    black on both sides so it sits at [center-TRANSITION_S/2, +TRANSITION_S/2]
    on a body-length canvas, then screen-blended — black screens to identity, so
    the body is untouched except for the flash window. Returns the new body path
    (or the original if there are no placements).
    """
    if not placements:
        return body
    out = workdir / "body_tx.mp4"
    # blend in RGB (gbrp): screen on YUV would corrupt the chroma channels, and
    # the tpad "black" padding is only true-black (screen identity) in RGB.
    v = ffmpeg.input(str(body)).video.filter("format", "gbrp")
    for clip, center in placements:
        start = max(center - TRANSITION_S / 2, 0.0)
        stop = max(body_dur - start - TRANSITION_S, 0.0)
        tx = (
            ffmpeg.input(str(clip)).video
            .filter("scale", W, H).filter("setsar", 1).filter("fps", FPS)
            .filter("format", "gbrp")
            .filter("trim", end=TRANSITION_S).filter("setpts", "PTS-STARTPTS")
            .filter("tpad", start_duration=round(start, 3),
                    stop_duration=round(stop, 3), color="black")
        )
        v = ffmpeg.filter([v, tx], "blend", all_mode="screen", all_opacity=TRANSITION_OPACITY)
    v = v.filter("format", "yuv420p")
    run_ff(ffmpeg.output(
        v, str(out),
        vcodec="libx264", pix_fmt="yuv420p", preset="veryfast", crf=20, r=FPS, **{"an": None},
    ))
    return out


def assemble_final(
    body: Path,
    body_dur: float,
    leak: Path | None,
    end_png: Path | None,
    end_card_s: float,
    narration: Path,
    music: Path | None,
    out: Path,
    stylize: bool = True,
    captions: Path | None = None,
    film_matte: Path | None = None,
) -> float:
    """Pass 2: screen-blend leak + film matte, crossfade end card, stylize, mix
    audio → final mp4.

    Returns the final video duration in seconds.
    """
    # --- video chain ---
    v = ffmpeg.input(str(body)).video

    if leak is not None:
        # Pre-multiply the leak's alpha, then screen-blend (shortest=1 so the
        # infinitely-looped leak doesn't extend the body).
        lk = (
            ffmpeg.input(str(leak), stream_loop=-1).video
            .filter("scale", W, H).filter("setsar", 1)
            .filter("fps", FPS).filter("format", "rgba")
            .filter("colorchannelmixer", aa=LEAK_ALPHA)
        )
        v = ffmpeg.filter(
            [v, lk], "blend",
            all_mode="screen", all_opacity=LEAK_SCREEN_OPACITY, shortest=1,
        ).filter("format", "yuv420p")

    if film_matte is not None:
        # Vintage film-grain / VHS texture, looped and screen-blended faintly over
        # the whole video (shortest=1 so the looped texture doesn't extend it).
        # Blend in RGB (gbrp) — screen on YUV corrupts chroma → a purple cast.
        fm = (
            ffmpeg.input(str(film_matte), stream_loop=-1).video
            .filter("scale", W, H).filter("setsar", 1)
            .filter("fps", FPS).filter("format", "gbrp")
        )
        v = ffmpeg.filter(
            [v.filter("format", "gbrp"), fm], "blend",
            all_mode="screen", all_opacity=FILM_MATTE_OPACITY, shortest=1,
        ).filter("format", "yuv420p")

    total = body_dur
    if end_card_s > 0 and end_png is not None:
        fade_out_st = max(end_card_s - END_CARD_FADE_S, 0.0)
        ec = (
            ffmpeg.input(str(end_png), loop=1, t=round(end_card_s, 3)).video
            .filter("scale", W, H).filter("setsar", 1)
            .filter("fps", FPS).filter("format", "yuv420p")
            .filter("fade", t="in", st=0, d=END_CARD_FADE_S)
            .filter("fade", t="out", st=round(fade_out_st, 3), d=END_CARD_FADE_S)
            .filter("settb", f"1/{FPS}")
        )
        # xfade requires both inputs to share a timebase — normalize the body side too.
        vb = v.filter("settb", f"1/{FPS}")
        offset = max(body_dur - END_CARD_FADE_S, 0.0)
        v = ffmpeg.filter(
            [vb, ec], "xfade",
            transition="fade", duration=END_CARD_FADE_S, offset=round(offset, 3),
        )
        total = body_dur + end_card_s - END_CARD_FADE_S

    # Stylize the whole video: film grain + soft vignette + a filmic grade
    # (gentle contrast, slight desaturation, subtle teal-shadow/warm-highlight).
    if stylize:
        v = (
            v.filter("noise", alls=GRAIN_STRENGTH, allf="t")
            .filter("eq", contrast=GRADE_CONTRAST, brightness=0.0,
                    saturation=GRADE_SATURATION, gamma=GRADE_GAMMA)
            .filter("colorbalance", rs=-0.04, bs=0.04, rh=0.05, bh=-0.05)
            .filter("vignette", "PI/4.2")
        )

    # --- audio chain: narration (lightly compressed) + music ducked under it ---
    narr = ffmpeg.input(str(narration)).audio.filter(
        "acompressor", threshold=0.178, ratio=3, attack=5, release=80,
    )
    if music is not None:
        # asplit the narration: one copy is the sidechain key, one goes to the mix.
        narr_split = narr.filter_multi_output("asplit", 2)
        bed = (
            ffmpeg.input(str(music), stream_loop=-1).audio
            .filter("atrim", start=0, end=round(total, 3))
            .filter("volume", MUSIC_LEVEL)
        )
        # Gentle duck so the music stays clearly audible under the narration —
        # the old ratio=8 / threshold=0.04 ducked it to near-silence the whole video.
        duck = ffmpeg.filter(
            [bed, narr_split[1]], "sidechaincompress",
            threshold=0.2, ratio=2.5, attack=20, release=250,
        )
        a = ffmpeg.filter(
            [narr_split[0], duck], "amix",
            inputs=2, duration="longest", normalize=0,
        ).filter("alimiter", limit=0.95)
    else:
        a = narr

    out_kwargs = {
        "t": round(total, 3),
        "vcodec": "libx264", "pix_fmt": "yuv420p", "preset": "veryfast",
        "crf": 20, "r": FPS, "acodec": "aac", "movflags": "+faststart",
        # Cap bitrate so grain/film-noise can't balloon a long render to multi-GB.
        "b:a": "192k", "maxrate": "8M", "bufsize": "16M",
    }
    if captions is not None:
        # Soft subtitle track (mov_text) — portable everywhere and imported by
        # YouTube as captions. (Always-on burn-in needs an ffmpeg built with
        # libass + the `subtitles` filter, which this build lacks.)
        sub = ffmpeg.input(str(captions))
        out_kwargs["c:s"] = "mov_text"
        run_ff(ffmpeg.output(v, a, sub, str(out), **out_kwargs))
    else:
        run_ff(ffmpeg.output(v, a, str(out), **out_kwargs))
    return total


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("voice_mp3", type=Path)
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--timing", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("videos"))
    ap.add_argument("--dummy-broll", action="store_true")
    ap.add_argument("--no-overlays", action="store_true")
    ap.add_argument("--no-stylize", action="store_true")
    ap.add_argument("--no-music", action="store_true")
    ap.add_argument("--no-transitions", action="store_true",
                    help="Disable transition flashes at chapter boundaries")
    ap.add_argument("--music", type=Path, default=None)
    ap.add_argument("--captions", type=Path, default=None,
                    help="Burn in a subtitle .srt over the video (from captions_gen.py)")
    ap.add_argument("--scene-len-s", type=float, default=None)
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    load_dotenv_safe(ROOT / ".env")
    channel = yaml.safe_load(args.config.read_text())
    timing = json.loads(args.timing.read_text())
    if args.seed is not None:
        random.seed(args.seed)

    slug = channel["channel"]["slug"]
    palette = channel["visuals"]["palette_hex"]
    scene_len = args.scene_len_s or float(channel["visuals"].get("avg_scene_length_s", 25))
    end_card_text = channel.get("branding", {}).get("end_card_text", "")
    end_card_ms = int(channel.get("branding", {}).get("end_card_ms", 0))
    channel_name = channel["channel"].get("name", "")

    out_dir = args.out / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    base = args.voice_mp3.stem
    workdir = Path(tempfile.mkdtemp(prefix=f"vasm_{slug}_"))
    print(f"[video_assemble] workdir={workdir}  dummy_broll={args.dummy_broll}")

    pexels_key = os.environ.get("PEXELS_API_KEY")
    if not args.dummy_broll and not pexels_key:
        print("  (no PEXELS_API_KEY → palette fallback)")
        args.dummy_broll = True
    if args.dummy_broll:
        print("  ⚠️  DUMMY/TEST MODE: solid palette clips, NOT real stock footage. "
              "Run without --dummy-broll (PEXELS_API_KEY set) for a real video.",
              file=sys.stderr)

    # Narration is the source of truth for length — size B-roll to span it.
    narration_dur = probe_duration(args.voice_mp3)
    print(f"  narration={narration_dur:.1f}s")

    # 1) Pre-render every B-roll segment ----------------------------------
    cache_dir = ROOT / "broll_cache"
    cache_dir.mkdir(exist_ok=True)
    segments = render_broll_segments(
        timing, palette, scene_len, narration_dur, cache_dir, workdir,
        args.dummy_broll, pexels_key,
    )
    if not segments:
        print("!! no B-roll segments produced", file=sys.stderr)
        return 1

    # 2) Crossfade-concat the body ----------------------------------------
    print("  [pass 1/2] xfade-concat body ...")
    seg_durs = [probe_duration(p) for p, _ in segments]   # probe once, share below
    body_path, body_dur = build_body(segments, workdir, durations=seg_durs)
    print(f"    body_dur={body_dur:.1f}s")

    # 2b) Transition flashes at chapter boundaries ------------------------
    if not args.no_transitions:
        offsets = xfade_offsets(seg_durs)
        boundaries = [b for b in chapter_boundary_indices(timing, scene_len) if b < len(offsets)]
        clips = pick_transitions(len(boundaries))
        placements = [
            (clips[i], offsets[b] + XFADE_S / 2.0) for i, b in enumerate(boundaries)
        ] if clips else []
        if placements:
            print(f"  transitions: {len(placements)} clip(s) at chapter cuts")
            body_path = apply_transitions(body_path, body_dur, placements, workdir)
            body_dur = probe_duration(body_path)   # re-probe: tpad rounding can shift it slightly
        elif boundaries:
            print("  ⚠️  no transition clips in assets/overlays/transitions/ "
                  "(skipping transition flashes).", file=sys.stderr)

    # 3) Overlay + end card + audio ---------------------------------------
    leak = None if args.no_overlays else pick_overlay("light_leak")
    if leak:
        print(f"  overlay light-leak: {leak.name}")
    elif not args.no_overlays:
        print("  ⚠️  no light-leak overlay in assets/overlays/light_leak/ "
              "— run fetch_assets.py (video will have no overlay).", file=sys.stderr)

    film_matte = None if args.no_overlays else pick_overlay("film_matte")
    if film_matte:
        print(f"  film matte: {film_matte.name}")

    end_card_s = (end_card_ms / 1000.0) if (end_card_text and end_card_ms > 0) else 0.0
    end_png = None
    if end_card_s > 0:
        end_png = workdir / "end_card.png"
        render_end_card_png(end_card_text, channel_name, palette, end_png)
        print(f"  end card: {end_card_s:.1f}s")

    music = None if args.no_music else pick_music(channel, args.music)
    if music:
        print(f"  music bed: {music.name}")
    elif not args.no_music:
        print("  ⚠️  no music in assets/music/ — run fetch_assets.py "
              "(video will have NO background music).", file=sys.stderr)

    if args.captions:
        print(f"  subtitles: {args.captions.name}")

    final = out_dir / f"{base}.mp4"
    print(f"  [pass 2/2] blend + mux → {final}")
    total = assemble_final(
        body_path, body_dur, leak, end_png, end_card_s,
        args.voice_mp3, music, final, stylize=not args.no_stylize,
        captions=args.captions, film_matte=film_matte,
    )

    print(f"\nFinal → {final}  ({total/60:.1f} min)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
