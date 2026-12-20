"""Get a source video, either from a URL (yt-dlp) or a local path."""

from __future__ import annotations

import os
import re
import shutil


def _slugify(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", text).strip("-")
    return slug[:40] or "video"


def safe_id(value: str) -> str:
    """A single path component: letters, digits, '-' and '_' only (no '/' or '..')."""
    return _slugify(str(value))


def resolve_source(source: str, raw_dir: str) -> tuple[str, str]:
    """Return (local_video_path, source_id).

    source_id names the output folder: the YouTube id for a URL, or the file
    stem for a local file.
    """
    os.makedirs(raw_dir, exist_ok=True)

    if _looks_like_url(source):
        return _download(source, raw_dir)

    if not os.path.exists(source):
        raise FileNotFoundError(f"Local file not found: {source}")

    stem = _slugify(os.path.splitext(os.path.basename(source))[0])
    dest = os.path.join(raw_dir, os.path.basename(source))
    if os.path.abspath(source) != os.path.abspath(dest):
        shutil.copy2(source, dest)
    return dest, stem


def _looks_like_url(source: str) -> bool:
    return source.startswith(("http://", "https://", "www."))


def _download(url: str, raw_dir: str) -> tuple[str, str]:
    import yt_dlp

    # Probe first so the output folder is named by the real video id.
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    video_id = safe_id(info.get("id") or info.get("title") or "video")

    out_tmpl = os.path.join(raw_dir, f"{video_id}.%(ext)s")
    opts = {
        # Merge best mp4 video + m4a audio; fall back to any best single file.
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "overwrites": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    for ext in ("mp4", "mkv", "webm", "mov"):
        candidate = os.path.join(raw_dir, f"{video_id}.{ext}")
        if os.path.exists(candidate):
            return candidate, video_id
    raise RuntimeError(f"Download finished but no video file found for {video_id}")
