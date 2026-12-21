"""Orchestrate the full clip-making pipeline."""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import captions, download, media, subtitles, transcribe
from .highlights import Clip, pick_clips


@dataclass
class Options:
    num_clips: int = 3
    min_duration: float = 20.0
    max_duration: float = 60.0
    model: str = "base"
    picker: str = "heuristic"  # "heuristic" | "llm"
    reframe: str = "fit"  # "fit" (blurred fill) | "crop"
    captions: str = "simple"  # "simple" | "animated" (WIP, slow) | "none"
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    output_root: str = "clips_output"


@dataclass
class Result:
    source_id: str
    video_path: str
    clips: list[Clip]
    clip_files: list[str]
    out_dir: str


def _log(msg: str) -> None:
    print(msg, flush=True)


def run(source: str, opts: Options) -> Result:
    # Each video gets its own folder: clips_output/<id>/{raw,subtitles,clips}
    root = opts.output_root
    tmp_raw = os.path.join(root, "_incoming")

    _log(f"[1/4] Resolving source: {source}")
    video_path, source_id = download.resolve_source(source, tmp_raw)

    source_id = download.safe_id(source_id)
    out_dir = os.path.join(root, source_id)
    raw_dir = os.path.join(out_dir, "raw")
    sub_dir = os.path.join(out_dir, "subtitles")
    clip_dir = os.path.join(out_dir, "clips")
    audio_dir = os.path.join(sub_dir, "audio_temp")
    for d in (raw_dir, sub_dir, clip_dir, audio_dir):
        os.makedirs(d, exist_ok=True)

    # Move the resolved video into this video's raw/ folder.
    final_video = os.path.join(raw_dir, os.path.basename(video_path))
    if os.path.abspath(video_path) != os.path.abspath(final_video):
        os.replace(video_path, final_video)
    video_path = final_video

    duration = media.probe_duration(video_path)
    _log(f"      id={source_id}  duration={duration:.1f}s")

    _log("[2/4] Extracting audio + transcribing (first run downloads the model)…")
    wav = media.extract_audio(video_path, os.path.join(audio_dir, "audio.wav"))
    tx = transcribe.transcribe(wav, model_name=opts.model)
    if not tx.duration:
        tx.duration = duration
    _log(f"      language={tx.language}  segments={len(tx.segments)}")

    _log(f"[3/4] Selecting {opts.num_clips} moments (picker={opts.picker})…")
    clips = pick_clips(
        tx,
        opts.num_clips,
        opts.min_duration,
        opts.max_duration,
        picker=opts.picker,
        base_url=opts.llm_base_url,
        api_key=opts.llm_api_key,
        model=opts.llm_model,
    )
    for i, c in enumerate(clips, 1):
        _log(f"      {i}. {c.start:6.1f}-{c.end:6.1f}s  [{c.score:.2f}] {c.title}  ({c.reason})")

    _log("[4/4] Cutting vertical clips with burned-in captions…")
    clip_files: list[str] = []
    for i, c in enumerate(clips, 1):
        safe = _safe_name(c.title)
        cues = subtitles.clip_cues(tx.segments, c.start, c.end)
        if not cues:
            _log(f"      - skipped {c.start:.1f}-{c.end:.1f}s: no speech to caption")
            continue

        # Render caption PNGs and burn them in via overlay.
        png_dir = os.path.join(audio_dir, f"clip_{i:02d}_cues")
        if opts.captions == "none":
            overlays = []
        elif opts.captions == "animated":
            groups = subtitles.clip_word_groups(tx.segments, c.start, c.end)
            overlays = (
                captions.render_word_overlays(groups, media.VERTICAL_W, png_dir)
                if groups
                else captions.render_overlays(cues, media.VERTICAL_W, png_dir)
            )
        else:  # simple
            overlays = captions.render_overlays(cues, media.VERTICAL_W, png_dir)

        name = f"clip_{i:02d}_{safe}"
        # Render into scratch first; a clip reaches clips/ only with valid captions.
        scratch = os.path.join(audio_dir, f"{name}.mp4")
        media.cut_vertical_clip(video_path, c.start, c.end - c.start, scratch, overlays=overlays, reframe=opts.reframe)

        # Keep the SRT inside the span where the encoded clip has both picture and sound.
        first, last = media.playback_window(scratch)
        cues = subtitles.normalize_cues(cues, first, last)
        if not cues:
            _log(f"      - skipped {c.start:.1f}-{c.end:.1f}s: no captions inside the encoded clip")
            continue
        subtitles.write_srt(cues, os.path.join(sub_dir, f"{name}.srt"))
        out = os.path.join(clip_dir, f"{name}.mp4")
        os.replace(scratch, out)
        clip_files.append(out)
        _log(f"      ✓ {out}  ({len(cues)} captions)")

    _log(f"\nDone. {len(clip_files)} clips in {clip_dir}")
    return Result(source_id, video_path, clips, clip_files, out_dir)


def _safe_name(title: str, limit: int = 24) -> str:
    keep = "".join(ch if ch.isalnum() or ch in " _-" else "" for ch in title)
    return ("_".join(keep.split())[:limit]).strip("_") or "clip"
