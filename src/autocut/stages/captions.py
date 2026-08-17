from __future__ import annotations

import re
import subprocess
from pathlib import Path

from ..utils import run
from .edl import load_words

FONT = "/System/Library/Fonts/Helvetica.ttc"


def words_to_srt(words: list[dict], path: Path) -> Path:
    """Group words into subtitle lines (~8 words, max 3s)."""

    def ts(t: float) -> str:
        ms = int(round(t * 1000))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    lines: list[str] = []
    idx = 1
    buf: list[dict] = []
    start = None
    for w in words:
        if not buf:
            start = w["start"]
        buf.append(w)
        span = w["end"] - start
        if len(buf) >= 8 or span >= 3.0:
            text = " ".join(b["word"] for b in buf)
            lines.append(f"{idx}\n{ts(start)} --> {ts(w['end'])}\n{text}\n")
            idx += 1
            buf = []
    if buf:
        text = " ".join(b["word"] for b in buf)
        lines.append(f"{idx}\n{ts(start)} --> {ts(buf[-1]['end'])}\n{text}\n")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _srt_to_cues(srt: Path) -> list[dict]:
    """Parse SRT into [{start_s, end_s, text}]."""
    cues: list[dict] = []
    blocks = re.split(r"\n\s*\n", srt.read_text(encoding="utf-8").strip())
    for block in blocks:
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 2 or "-->" not in lines[1]:
            continue
        start_str, end_str = lines[1].split("-->")
        text = " ".join(lines[2:]).strip()
        cues.append({"start_s": _srt_sec(start_str), "end_s": _srt_sec(end_str), "text": text})
    return cues


def _srt_sec(s: str) -> float:
    hh, mm, rest = s.strip().split(":")
    ss, ms = rest.split(",")
    return int(hh) * 3600 + int(mm) * 60 + int(ss) + int(ms) / 1000.0


def _render_caption_png(text: str, out: Path, width: int = 1200) -> Path:
    """Render one caption as a transparent PNG with white text + dark stroke."""
    height = 110
    magick = subprocess.run(
        [
            "magick", "-size", f"{width}x{height}", "xc:none",
            "-fill", "black", "-stroke", "none",
            "-font", FONT, "-pointsize", "42", "-gravity", "center",
            "-annotate", "+0+0", text,
        ],
        capture_output=True, text=True,
    )
    # measure actual text width; re-render at natural width if needed
    base = subprocess.run(
        [
            "magick", "-font", FONT, "-pointsize", "42", "label:" + text,
            "-trim", "+repage", "info:",
        ],
        capture_output=True, text=True,
    )
    m = re.search(r"(\d+)x(\d+)", base.stdout)
    tw, th = (int(m.group(1)), int(m.group(2))) if m else (width, height)
    pad_x, pad_y = int(tw * 0.12) + 40, 28
    final_w, final_h = tw + pad_x * 2, th + pad_y * 2
    run([
        "magick",
        "-size", f"{final_w}x{final_h}", "xc:none",
        "-fill", "black", "-stroke", "black", "-strokewidth", "4",
        "-font", FONT, "-pointsize", "42", "-gravity", "center",
        "-annotate", "+0+0", text,
        "-fill", "white", "-stroke", "none",
        "-font", FONT, "-pointsize", "42", "-gravity", "center",
        "-annotate", "+0+0", text,
        str(out),
    ])
    return out


def burn_captions(video: Path, srt: Path, out_dir: Path) -> Path:
    """Burn captions without libass: render each cue to a PNG, overlay via ffmpeg."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "captioned.mp4"
    if out.exists():
        return out

    cues = _srt_to_cues(srt)
    if not cues:
        run(["ffmpeg", "-y", "-i", str(video), "-c", "copy", str(out)])
        return out

    png_dir = out_dir / "cap-pngs"
    png_dir.mkdir(parents=True, exist_ok=True)
    pngs: list[Path] = []
    for i, cue in enumerate(cues):
        p = png_dir / f"cue-{i:03d}.png"
        _render_caption_png(cue["text"], p)
        pngs.append(p)

    # ffmpeg inputs: [0]=video, [1..N]=caption PNGs (looped)
    inputs: list[str] = ["-i", str(video)]
    for p in pngs:
        inputs += ["-loop", "1", "-i", str(p)]

    # chained overlays, each enabled during its cue window
    fc_parts: list[str] = []
    prev = "0:v"
    for i, (png, cue) in enumerate(zip(pngs, cues)):
        lbl = f"v{i+1}"
        fc_parts.append(
            f"[{prev}][{i+1}:v]overlay=x=(W-w)/2:y=H-h-120:"
            f"enable='between(t,{cue['start_s']:.3f},{cue['end_s']:.3f})'[{lbl}]"
        )
        prev = lbl

    run([
        "ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(fc_parts),
        "-map", f"[{prev}]", "-map", "0:a?",
        "-c:v", "libx264", "-crf", "18", "-preset", "fast",
        "-c:a", "copy", "-movflags", "+faststart", "-shortest", str(out),
    ])
    return out
