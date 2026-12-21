#!/usr/bin/env python3
"""
video2pdf — download a YouTube video and convert it into a PDF for analysis.

The PDF contains:
  • Page 1: metadata (title, channel, duration, views, description, tags)
  • Page 2+: a frame-by-frame storyboard — one row per sampled frame with
    timestamp, thumbnail, scene-change indicator, and aligned transcript text.

Usage:
    ./video2pdf.py <youtube_url> [--every 4] [--out out/] [--scene 0.30]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image
from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import (
    Image as RLImage,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

YT_DLP = shutil.which("yt-dlp") or "yt-dlp"
FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Frame:
    timestamp: float        # seconds
    image_path: Path        # PNG/JPEG on disk
    is_scene_change: bool   # extracted via ffmpeg scene filter
    transcript: str         # transcript text covering this window


@dataclass
class VideoMeta:
    id: str
    title: str
    uploader: str
    channel_url: str
    duration: float
    upload_date: str
    view_count: int
    like_count: int | None
    description: str
    tags: list[str]
    categories: list[str]
    thumbnail: str
    webpage_url: str
    fps: float | None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kwargs)


def hhmmss(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def extract_video_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url)
    if not m:
        raise SystemExit(f"Could not parse YouTube ID from URL: {url}")
    return m.group(1)


# ---------------------------------------------------------------------------
# Step 1: download + metadata
# ---------------------------------------------------------------------------


def fetch_metadata(url: str) -> VideoMeta:
    proc = run([YT_DLP, "-J", "--no-warnings", url])
    info = json.loads(proc.stdout)
    return VideoMeta(
        id=info.get("id", ""),
        title=info.get("title", ""),
        uploader=info.get("uploader") or info.get("channel") or "",
        channel_url=info.get("channel_url") or info.get("uploader_url") or "",
        duration=float(info.get("duration") or 0),
        upload_date=info.get("upload_date", ""),
        view_count=int(info.get("view_count") or 0),
        like_count=info.get("like_count"),
        description=(info.get("description") or "").strip(),
        tags=list(info.get("tags") or []),
        categories=list(info.get("categories") or []),
        thumbnail=info.get("thumbnail", ""),
        webpage_url=info.get("webpage_url", url),
        fps=float(info.get("fps")) if info.get("fps") else None,
    )


def download_video(url: str, dst_dir: Path) -> Path:
    out_template = str(dst_dir / "%(id)s.%(ext)s")
    run(
        [
            YT_DLP,
            "-f",
            "bv*[height<=720]+ba/b[height<=720]/b",
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
            "--no-warnings",
            "--quiet",
            url,
        ]
    )
    files = sorted(dst_dir.glob("*.mp4"))
    if not files:
        raise SystemExit("yt-dlp did not produce an mp4 file")
    return files[0]


# ---------------------------------------------------------------------------
# Step 2: transcript
# ---------------------------------------------------------------------------


def _normalize_segments(raw) -> list[dict]:
    """Coerce either FetchedTranscriptSnippet objects or dicts into plain dicts."""
    out: list[dict] = []
    for seg in raw:
        if isinstance(seg, dict):
            out.append(
                {
                    "start": float(seg.get("start", 0)),
                    "duration": float(seg.get("duration", 0)),
                    "text": str(seg.get("text", "")),
                }
            )
        else:
            out.append(
                {
                    "start": float(getattr(seg, "start", 0)),
                    "duration": float(getattr(seg, "duration", 0)),
                    "text": str(getattr(seg, "text", "")),
                }
            )
    return out


def fetch_transcript(video_id: str) -> list[dict]:
    """Returns a list of {start, duration, text}. Empty list if unavailable."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
    except Exception:
        return []
    # New class-based API (v1.x): YouTubeTranscriptApi().fetch(...)
    try:
        api = YouTubeTranscriptApi()
        return _normalize_segments(api.fetch(video_id, languages=["en", "en-US", "en-GB"]))
    except Exception:
        pass
    # Legacy static API (<= 0.6.x)
    try:
        return _normalize_segments(
            YouTubeTranscriptApi.get_transcript(  # type: ignore[attr-defined]
                video_id, languages=["en", "en-US", "en-GB"]
            )
        )
    except Exception:
        pass
    # Last resort: list + translate
    try:
        api = YouTubeTranscriptApi()
        tl = api.list(video_id)  # type: ignore[attr-defined]
        for t in tl:
            try:
                return _normalize_segments(t.translate("en").fetch())
            except Exception:
                continue
        for t in tl:
            try:
                return _normalize_segments(t.fetch())
            except Exception:
                continue
    except Exception:
        pass
    return []


def transcript_for_window(
    transcript: list[dict], start: float, end: float
) -> str:
    parts: list[str] = []
    for seg in transcript:
        s = float(seg.get("start", 0))
        d = float(seg.get("duration", 0))
        e = s + d
        if e < start or s > end:
            continue
        text = (seg.get("text") or "").replace("\n", " ").strip()
        if text:
            parts.append(text)
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Step 3: frames
# ---------------------------------------------------------------------------


def detect_scene_changes(video: Path, threshold: float) -> list[float]:
    """Return list of timestamps where ffmpeg detects a scene change."""
    cmd = [
        FFMPEG,
        "-hide_banner",
        "-i",
        str(video),
        "-filter:v",
        f"select='gt(scene,{threshold})',showinfo",
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    times: list[float] = []
    for line in proc.stderr.splitlines():
        m = re.search(r"pts_time:([0-9]+\.?[0-9]*)", line)
        if m:
            times.append(float(m.group(1)))
    return times


def extract_frame(video: Path, t: float, out_path: Path, width: int = 640) -> None:
    cmd = [
        FFMPEG,
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{t:.3f}",
        "-i",
        str(video),
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:-2",
        "-y",
        str(out_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def build_frame_timeline(
    video: Path,
    duration: float,
    every_seconds: float,
    scene_threshold: float,
    frames_dir: Path,
) -> tuple[list[Frame], set[float]]:
    """Produce a sorted timeline of frames: uniform samples + scene changes."""
    scene_times = detect_scene_changes(video, scene_threshold)
    scene_set = {round(t, 2) for t in scene_times}

    uniform = [i * every_seconds for i in range(int(duration // every_seconds) + 1)]
    if uniform and uniform[-1] < duration - 0.5:
        uniform.append(duration - 0.1)

    merged = sorted({round(t, 2) for t in uniform} | scene_set)
    merged = [t for t in merged if 0 <= t <= duration]

    # Deduplicate timestamps that are within 1.5s of each other; prefer scene-change ones.
    deduped: list[float] = []
    for t in merged:
        if deduped and abs(t - deduped[-1]) < 1.5:
            # if current is scene change and previous isn't, replace
            if t in scene_set and deduped[-1] not in scene_set:
                deduped[-1] = t
            continue
        deduped.append(t)

    frames: list[Frame] = []
    frames_dir.mkdir(parents=True, exist_ok=True)
    for i, t in enumerate(deduped):
        out = frames_dir / f"frame_{i:04d}_{int(t):06d}.jpg"
        try:
            extract_frame(video, t, out)
        except subprocess.CalledProcessError:
            continue
        if not out.exists() or out.stat().st_size == 0:
            continue
        frames.append(
            Frame(
                timestamp=t,
                image_path=out,
                is_scene_change=(round(t, 2) in scene_set),
                transcript="",
            )
        )
    return frames, scene_set


# ---------------------------------------------------------------------------
# Step 4: PDF
# ---------------------------------------------------------------------------


def build_pdf(
    meta: VideoMeta,
    frames: list[Frame],
    out_pdf: Path,
    transcript: list[dict],
    every_seconds: float,
) -> None:
    styles = getSampleStyleSheet()
    h1 = styles["Heading1"]
    h2 = styles["Heading2"]
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=10, leading=13)
    small = ParagraphStyle("small", parent=styles["BodyText"], fontSize=8, leading=10)
    mono = ParagraphStyle(
        "mono", parent=styles["BodyText"], fontName="Courier", fontSize=8, leading=10
    )
    label = ParagraphStyle(
        "label",
        parent=styles["BodyText"],
        fontName="Helvetica-Bold",
        fontSize=8,
        leading=10,
        textColor=colors.HexColor("#444444"),
    )

    doc = SimpleDocTemplate(
        str(out_pdf),
        pagesize=LETTER,
        leftMargin=0.6 * inch,
        rightMargin=0.6 * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        title=meta.title,
        author=meta.uploader,
    )

    story: list = []

    # --- Cover / metadata page ---
    story.append(Paragraph(meta.title or "Untitled", h1))
    story.append(Paragraph(f"<b>Channel:</b> {meta.uploader}", body))
    story.append(Paragraph(f"<b>URL:</b> {meta.webpage_url}", body))
    story.append(
        Paragraph(
            f"<b>Duration:</b> {hhmmss(meta.duration)} &nbsp;&nbsp; "
            f"<b>FPS:</b> {meta.fps or '—'} &nbsp;&nbsp; "
            f"<b>Uploaded:</b> {meta.upload_date or '—'}",
            body,
        )
    )
    story.append(
        Paragraph(
            f"<b>Views:</b> {meta.view_count:,} &nbsp;&nbsp; "
            f"<b>Likes:</b> {meta.like_count if meta.like_count is not None else '—'}",
            body,
        )
    )
    if meta.categories:
        story.append(Paragraph(f"<b>Categories:</b> {', '.join(meta.categories)}", body))
    if meta.tags:
        story.append(Paragraph(f"<b>Tags:</b> {', '.join(meta.tags[:40])}", small))
    story.append(Spacer(1, 0.18 * inch))

    story.append(Paragraph("Description", h2))
    desc = (meta.description or "(no description)").replace("\n", "<br/>")
    story.append(Paragraph(desc, body))
    story.append(Spacer(1, 0.18 * inch))

    # --- Analysis summary ---
    scene_count = sum(1 for f in frames if f.is_scene_change)
    has_transcript = bool(transcript)
    story.append(Paragraph("Analysis Summary", h2))
    bullets = [
        f"Sampled <b>{len(frames)}</b> frames "
        f"(every ~{every_seconds:.0f}s + scene changes).",
        f"Detected <b>{scene_count}</b> scene cuts via ffmpeg scene filter.",
        f"Average scene length: "
        f"<b>{(meta.duration / max(scene_count, 1)):.1f}s</b>.",
        f"Transcript: {'available (' + str(len(transcript)) + ' segments)' if has_transcript else 'not available'}.",
    ]
    for b in bullets:
        story.append(Paragraph(f"• {b}", body))

    story.append(PageBreak())

    # --- Storyboard ---
    story.append(Paragraph("Storyboard", h1))
    story.append(
        Paragraph(
            "Each row is a sampled frame. Rows with a red SCENE tag mark "
            "ffmpeg-detected cuts. Transcript text on the right is the lines "
            "spoken in the window around the frame.",
            small,
        )
    )
    story.append(Spacer(1, 0.12 * inch))

    rows_per_page = 4
    for i, f in enumerate(frames):
        next_t = frames[i + 1].timestamp if i + 1 < len(frames) else meta.duration
        text = transcript_for_window(transcript, f.timestamp, next_t)
        if not text:
            text = "(no speech in window)"

        # PIL — clamp height
        try:
            with Image.open(f.image_path) as im:
                w, h = im.size
        except Exception:
            continue
        target_w = 2.6 * inch
        target_h = target_w * (h / w)
        img = RLImage(str(f.image_path), width=target_w, height=target_h)

        scene_tag = (
            '<font color="#c0392b"><b>SCENE</b></font>' if f.is_scene_change else ""
        )
        meta_cell = [
            Paragraph(f"<b>{hhmmss(f.timestamp)}</b>", label),
            Paragraph(f"t = {f.timestamp:.2f}s", mono),
            Paragraph(scene_tag, small),
        ]
        text_cell = [
            Paragraph("<b>Transcript</b>", label),
            Paragraph(text, body),
        ]

        table = Table(
            [[meta_cell, img, text_cell]],
            colWidths=[0.9 * inch, target_w + 0.1 * inch, 3.4 * inch],
        )
        table.setStyle(
            TableStyle(
                [
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#dddddd")),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]
            )
        )
        story.append(table)

        if (i + 1) % rows_per_page == 0:
            story.append(PageBreak())

    # --- Full transcript appendix ---
    if transcript:
        story.append(PageBreak())
        story.append(Paragraph("Full Transcript", h1))
        for seg in transcript:
            s = float(seg.get("start", 0))
            text = (seg.get("text") or "").replace("\n", " ").strip()
            if not text:
                continue
            story.append(
                Paragraph(f"<font color='#888888'>[{hhmmss(s)}]</font> {text}", small)
            )

    doc.build(story)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("url", help="YouTube URL")
    ap.add_argument(
        "--every",
        type=float,
        default=4.0,
        help="Sample a uniform frame every N seconds (default: 4)",
    )
    ap.add_argument(
        "--scene",
        type=float,
        default=0.15,
        help="Scene-change threshold for ffmpeg select filter (default: 0.15)",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=Path("out"),
        help="Output directory (default: ./out)",
    )
    ap.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep temp working directory (frames, mp4)",
    )
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)

    video_id = extract_video_id(args.url)
    workdir = Path(tempfile.mkdtemp(prefix=f"v2pdf_{video_id}_"))
    print(f"[1/5] workdir: {workdir}")

    try:
        print("[2/5] fetching metadata...")
        meta = fetch_metadata(args.url)
        print(f"      title:    {meta.title}")
        print(f"      duration: {hhmmss(meta.duration)} ({meta.duration:.1f}s)")

        print("[3/5] downloading video (≤720p)...")
        video_path = download_video(args.url, workdir)
        print(f"      saved: {video_path.name} ({video_path.stat().st_size/1e6:.1f} MB)")

        print("[3.5/5] fetching transcript...")
        transcript = fetch_transcript(video_id)
        print(f"        transcript segments: {len(transcript)}")

        print("[4/5] sampling frames + detecting scene changes...")
        frames, scene_set = build_frame_timeline(
            video_path,
            meta.duration,
            args.every,
            args.scene,
            workdir / "frames",
        )
        print(f"      frames: {len(frames)}  (scene cuts: {len(scene_set)})")

        out_pdf = args.out / f"{video_id}_{re.sub(r'[^A-Za-z0-9_-]+', '_', meta.title)[:60]}.pdf"
        print(f"[5/5] building PDF: {out_pdf}")
        build_pdf(meta, frames, out_pdf, transcript, args.every)
        print(f"\nDone → {out_pdf}")
        return 0
    finally:
        if not args.keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
        else:
            print(f"(kept workdir: {workdir})")


if __name__ == "__main__":
    sys.exit(main())
