"""Publish-grade master encoder, strict ffprobe verification, thumbnail clipping check,
SRT captions, YouTube metadata (<= 5,000 chars), and SOURCES.md builder (Fable 5.2 learning h).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from video_studio import proc
from video_studio.agentic_director.audio_qc import media_timeout
from video_studio.agentic_director.models import (
    DirectorFormat,
    FactCheckReport,
    PublishKit,
    StoryboardScene,
    StyleFrame,
)

MAX_YOUTUBE_DESCRIPTION_CHARS = 5000
THUMBNAIL_SIZE = (1280, 720)


class PublishMasterRejectedError(ValueError):
    """Raised when a master MP4 fails broadcast publish verification (e.g. yuvj420p full-range)."""


def probe_video(mp4_path: Path, *, timeout_s: float = 30.0) -> dict[str, Any]:
    """Probe MP4 streams and container metadata with `ffprobe` via `proc.run_bounded`."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(mp4_path),
    ]
    res = proc.run_bounded(cmd, timeout=media_timeout(timeout_s), cpu_limit=True, text=True)
    if res.returncode != 0:
        raise PublishMasterRejectedError(f"ffprobe failed on {mp4_path}: {res.stderr[-300:]}")
    raw = json.loads(res.stdout)
    streams = raw.get("streams") or []
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
    astream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if vstream is None:
        raise PublishMasterRejectedError("Master MP4 has no video stream")
    if astream is None:
        raise PublishMasterRejectedError("Master MP4 has no audio stream")
    fmt = raw.get("format") or {}
    return {
        "codec_video": str(vstream.get("codec_name", "")),
        "codec_audio": str(astream.get("codec_name", "")),
        "width": int(vstream.get("width", 0)),
        "height": int(vstream.get("height", 0)),
        "pix_fmt": str(vstream.get("pix_fmt", "")),
        "color_range": str(vstream.get("color_range", "")),
        "color_space": str(vstream.get("color_space", "")),
        "color_primaries": str(vstream.get("color_primaries", "")),
        "color_transfer": str(vstream.get("color_transfer", "")),
        "r_frame_rate": str(vstream.get("r_frame_rate", "")),
        "duration_s": round(float(fmt.get("duration") or vstream.get("duration") or 0.0), 3),
        "size_bytes": int(fmt.get("size") or mp4_path.stat().st_size),
        "sample_rate": int(astream.get("sample_rate") or 0),
        "channels": int(astream.get("channels") or 0),
    }


def detect_black_frames(mp4_path: Path, *, timeout_s: float = 60.0) -> int:
    """Count blackdetect segments in the final MP4 (Fable target: 0 segments)."""
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-i",
        str(mp4_path),
        "-vf",
        "blackdetect=d=0.05:pix_th=0.08",
        "-an",
        "-f",
        "null",
        "-",
    ]
    res = proc.run_bounded(cmd, timeout=media_timeout(timeout_s), cpu_limit=True, text=True)
    return len(re.findall(r"black_start:", res.stderr))


def verify_publish_master(
    mp4_path: Path,
    *,
    expected_format: DirectorFormat = "16:9",
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Strictly verify broadcast publish invariants and REJECT full-range (`yuvj420p` / `pc`) masters."""
    probe = probe_video(mp4_path, timeout_s=timeout_s)
    pix_fmt = probe["pix_fmt"]
    color_range = probe["color_range"]

    if pix_fmt == "yuvj420p" or color_range == "pc":
        raise PublishMasterRejectedError(
            f"Rejected full-range master (pix_fmt={pix_fmt!r}, color_range={color_range!r}); "
            "publish master must be yuv420p TV range (bt709)."
        )
    if pix_fmt != "yuv420p":
        raise PublishMasterRejectedError(f"Expected pix_fmt='yuv420p', got {pix_fmt!r}")
    if color_range != "tv":
        raise PublishMasterRejectedError(f"Expected color_range='tv', got {color_range!r}")
    if probe["color_primaries"] != "bt709" or probe["color_space"] != "bt709":
        raise PublishMasterRejectedError(
            f"Expected bt709 color tags, got primaries={probe['color_primaries']!r}, space={probe['color_space']!r}"
        )
    if probe["duration_s"] <= 0:
        raise PublishMasterRejectedError("Master duration must be > 0s")

    w, h = probe["width"], probe["height"]
    if expected_format == "16:9" and w <= h:
        raise PublishMasterRejectedError(f"Expected 16:9 landscape master, got {w}x{h}")
    if expected_format == "9:16" and h <= w:
        raise PublishMasterRejectedError(f"Expected 9:16 vertical master, got {w}x{h}")

    probe["black_frames_count"] = detect_black_frames(mp4_path, timeout_s=timeout_s)
    return probe


def encode_publish_master(
    scene_clips: list[Path],
    master_audio_wav: Path,
    out_mp4: Path,
    *,
    width: int,
    height: int,
    fps: int = 30,
    expected_format: DirectorFormat = "16:9",
    work_dir: Path,
    timeout_s: float = 240.0,
) -> tuple[Path, dict[str, Any]]:
    """Concatenate scene clips, mux master audio, encode TV-range yuv420p bt709 CRF 18 faststart, and verify."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    concat_file = work_dir / "master_video_concat.txt"
    concat_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in scene_clips) + "\n", encoding="utf-8")

    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-i",
        str(master_audio_wav),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-vf",
        (
            f"fps={fps},scale={width}:{height}:out_range=tv:out_color_matrix=bt709,"
            "format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709"
        ),
        "-c:v",
        "libx264",
        "-x264-params",
        "colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
        "-profile:v",
        "high",
        "-level:v",
        "4.2",
        "-crf",
        "18",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-color_range",
        "tv",
        "-colorspace",
        "bt709",
        "-color_primaries",
        "bt709",
        "-color_trc",
        "bt709",
        "-c:a",
        "aac",
        "-b:a",
        "256k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-shortest",
        str(out_mp4),
    ]
    res = proc.run_bounded(cmd, timeout=media_timeout(timeout_s), cpu_limit=True, text=True)
    if res.returncode != 0 or not out_mp4.is_file():
        raise PublishMasterRejectedError(f"Publish master encode failed: {res.stderr[-400:]}")

    probe = verify_publish_master(out_mp4, expected_format=expected_format, timeout_s=timeout_s)
    return out_mp4, probe


def _load_thumb_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        if os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def build_thumbnail_with_clipping_check(
    headline: str,
    hero_frame: Path | None,
    style_frame: StyleFrame,
    out_path: Path,
) -> tuple[Path, int, int, list[str]]:
    """Build a 1280x720 thumbnail and verify no text clips the safe frame margin (Fable h)."""
    w, h = THUMBNAIL_SIZE
    safe_margin_x = 64
    safe_margin_y = 56
    max_text_w = w - 2 * safe_margin_x
    max_text_h = h - 2 * safe_margin_y

    words = headline.upper().split()
    lines = [" ".join(words[:3]), " ".join(words[3:6])] if len(words) > 3 else [" ".join(words)]
    lines = [ln for ln in lines if ln.strip()][:2] or ["VIDEO"]

    bg = style_frame.palette.get("bg", "#0B1120")
    accent = style_frame.palette.get("accent", "#F59E0B")
    ink = style_frame.palette.get("ink", "#F8FAFC")

    defects: list[str] = []
    chosen_font = _load_thumb_font(92)
    # Iteratively downsize font until every line fits cleanly inside the safe margin (prevents edge clipping).
    probe_img = Image.new("RGB", (w, h), bg)
    probe_draw = ImageDraw.Draw(probe_img)
    for size in (96, 82, 70, 58, 48, 38):
        font = _load_thumb_font(size)
        boxes = [probe_draw.textbbox((0, 0), ln, font=font) for ln in lines]
        widest = max((b[2] - b[0]) for b in boxes)
        total_h = sum((b[3] - b[1]) for b in boxes) + 24 * max(0, len(lines) - 1)
        if widest <= max_text_w and total_h <= max_text_h:
            chosen_font = font
            break
    else:
        defects.append("headline_required_minimum_font_fit")

    if hero_frame is not None and hero_frame.is_file():
        img = Image.open(hero_frame).convert("RGB").resize((w, h))
    else:
        img = Image.new("RGB", (w, h), bg)

    draw = ImageDraw.Draw(img, "RGBA")
    draw.rectangle([(0, 0), (w, h)], fill=(11, 17, 32, 145))
    draw.rectangle([(safe_margin_x, safe_margin_y), (safe_margin_x + 180, safe_margin_y + 12)], fill=accent)

    y_cur = safe_margin_y + 42
    for ln in lines:
        bbox = draw.textbbox((safe_margin_x, y_cur), ln, font=chosen_font)
        if bbox[2] > w - safe_margin_x or bbox[3] > h - safe_margin_y:
            defects.append(f"clipped_text:{ln}")
        # Subtle shadow + crisp text
        draw.text((safe_margin_x + 4, y_cur + 4), ln, fill=(0, 0, 0, 210), font=chosen_font)
        draw.text((safe_margin_x, y_cur), ln, fill=ink, font=chosen_font)
        y_cur = bbox[3] + 24

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="JPEG", quality=92)
    return out_path, w, h, defects


def _srt_ts(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms_total, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def write_srt_captions(scenes: list[StoryboardScene], out_path: Path) -> Path:
    """Write SRT captions from ground-truth script text + rescaled per-scene word timings."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    blocks: list[str] = []
    cue_idx = 1
    offset = 0.0
    for scene in scenes:
        words = scene.word_timings
        if words:
            chunk_size = 7
            for i in range(0, len(words), chunk_size):
                chunk = words[i : i + chunk_size]
                start = offset + float(chunk[0]["start_s"])
                end = offset + max(float(chunk[-1]["end_s"]), float(chunk[0]["start_s"]) + 0.3)
                line = " ".join(str(w["word"]) for w in chunk)
                blocks.append(f"{cue_idx}\n{_srt_ts(start)} --> {_srt_ts(end)}\n{line}\n")
                cue_idx += 1
        else:
            end_ts = _srt_ts(offset + scene.target_duration_s)
            blocks.append(f"{cue_idx}\n{_srt_ts(offset)} --> {end_ts}\n{scene.narration_text}\n")
            cue_idx += 1
        offset += float(scene.target_duration_s)
    out_path.write_text("\n".join(blocks), encoding="utf-8")
    return out_path


def _fmt_chapter_ts(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def build_publish_kit(
    *,
    brief: str,
    title: str,
    scenes: list[StoryboardScene],
    style_frame: StyleFrame,
    factcheck: FactCheckReport | None,
    master_mp4: Path,
    master_probe: dict[str, Any],
    out_dir: Path,
) -> PublishKit:
    """Write the complete publish kit: verified MP4, 1280x720 thumb, SRT, metadata <=5000 chars, SOURCES.md."""
    out_dir.mkdir(parents=True, exist_ok=True)
    hero_frame = next((Path(s.review_frame_paths[0]) for s in scenes if s.review_frame_paths), None)
    thumb_path, tw, th, thumb_defects = build_thumbnail_with_clipping_check(
        title, hero_frame, style_frame, out_dir / "thumbnail.jpg"
    )
    srt_path = write_srt_captions(scenes, out_dir / "captions_en.srt")

    # Chapters from scene start offsets
    chapters: list[dict[str, Any]] = []
    offset = 0.0
    for scene in scenes:
        chapters.append({"timestamp": _fmt_chapter_ts(offset), "start_s": round(offset, 2), "title": scene.title})
        offset += float(scene.target_duration_s)

    ai_scene_count = sum(1 for s in scenes if s.ai_generated)
    ai_disclosure = (
        f"AI disclosure: Voiceover uses a stock synthetic voice; {ai_scene_count} illustrative scene(s) "
        "were AI-generated and carry an on-screen 'AI-GENERATED' label. Data charts and maps are code-drawn "
        "from verified primary sources; real individuals appear only in public-domain or licensed media."
    )

    claims = factcheck.claims if factcheck else []
    titles = [
        title,
        f"The Data Behind {title}",
        f"Why {title} Matters More Than You Think",
        f"{title}: Explained in {max(1, int(round(master_probe.get('duration_s', 60) / 60)))} Minutes",
    ]
    tags = sorted(
        {
            w.lower()
            for w in re.findall(r"[A-Za-z0-9]{4,}", f"{title} {brief}")
            if w.lower() not in {"that", "this", "with", "from", "about", "into", "your", "have"}
        }
    )[:15]

    chapter_lines = "\n".join(f"{c['timestamp']} {c['title']}" for c in chapters)
    source_lines = "\n".join(
        f"[{i + 1}] {c.source_title} — {c.source_url}" for i, c in enumerate(claims) if c.source_url
    )
    desc_parts = [
        f"{title}\n\n{brief}",
        f"Chapters:\n{chapter_lines}",
        ai_disclosure,
    ]
    if source_lines:
        desc_parts.append(f"Sources:\n{source_lines}")
    description = "\n\n".join(desc_parts)
    # Fable (h): strictly enforce YouTube <= 5,000-char description limit!
    if len(description) > MAX_YOUTUBE_DESCRIPTION_CHARS:
        footer = (
            "\n\n(Additional sources moved to SOURCES.md / pinned comment "
            "to stay within YouTube's 5,000-character limit.)"
        )
        description = description[: MAX_YOUTUBE_DESCRIPTION_CHARS - len(footer)].rstrip() + footer

    meta_payload = {
        "title": titles[0],
        "alternate_titles": titles[1:],
        "description": description,
        "description_chars": len(description),
        "chapters": chapters,
        "tags": tags,
        "ai_disclosure": ai_disclosure,
        "master_probe": master_probe,
    }
    metadata_json = out_dir / "metadata.json"
    metadata_json.write_text(json.dumps(meta_payload, indent=2) + "\n", encoding="utf-8")

    yt_md = out_dir / "youtube_metadata.md"
    yt_md.write_text(
        f"# {titles[0]}\n\n"
        f"## Alternate Titles\n"
        + "\n".join(f"- {t}" for t in titles[1:])
        + f"\n\n## Description ({len(description)} / {MAX_YOUTUBE_DESCRIPTION_CHARS} chars)\n\n"
        + description
        + f"\n\n## Tags\n{', '.join(tags)}\n",
        encoding="utf-8",
    )

    sources_md = out_dir / "SOURCES.md"
    src_body = ["# Sources & Fact-Check Evidence", ""]
    if claims:
        for i, claim in enumerate(claims, 1):
            src_body.append(
                f"{i}. **{claim.source_title}** ({claim.verdict.upper()}) — {claim.source_url}\n"
                f"   - Claim: {claim.claim_text}\n"
                f'   - Excerpt: "{claim.excerpt}"'
            )
            if claim.script_rewrite:
                src_body.append(f"   - Script revision applied: {claim.script_rewrite}")
    else:
        src_body.append("No external factual claims were required for this fixture run.")
    src_body.append("\n## Media & Provenance Credits\n")
    for s in scenes:
        origin = (
            s.licensed_media_source
            or s.source_line
            or (f"AI-generated ({s.provider_used})" if s.ai_generated else "Code-drawn graphic")
        )
        src_body.append(f"- `{s.scene_id}` ({s.kind}): {origin}")
    sources_md.write_text("\n".join(src_body) + "\n", encoding="utf-8")

    return PublishKit(
        master_mp4_path=str(master_mp4),
        thumbnail_path=str(thumb_path),
        thumbnail_width=tw,
        thumbnail_height=th,
        thumbnail_clipping_checked=True,
        thumbnail_clipping_defects=thumb_defects,
        captions_srt_path=str(srt_path),
        metadata_json_path=str(metadata_json),
        youtube_metadata_md_path=str(yt_md),
        sources_md_path=str(sources_md),
        master_probe=master_probe,
        description_chars=len(description),
        ai_disclosure=ai_disclosure,
        chapters=chapters,
        titles=titles,
        tags=tags,
    )
