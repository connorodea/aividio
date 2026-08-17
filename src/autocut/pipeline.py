from __future__ import annotations

import json
from pathlib import Path

from .config import AppConfig
from .library import Recording
from .qc import build_opencut, contact_sheet, probe, write_manifest
from .stages import captions, cut, edl, music, render, transcribe, voiceover


def run_pipeline(
    rec: Recording,
    cfg: AppConfig,
    voiceover_script: str | None = None,
    skip_music: bool = False,
    skip_burn: bool = False,
) -> dict[str, Path]:
    video = rec.raw_dir / rec.source.name

    # 1. transcribe
    words_json = transcribe.transcribe(video, cfg, rec.work_dir / "transcript")

    # 2. edl
    segs = edl.compute_keep_segments(
        words_json,
        cfg.pipeline.filler_words,
        cfg.pipeline.silence_threshold_s,
        cfg.pipeline.max_silence_s,
    )
    (rec.work_dir / "edl" / "segments.json").write_text(
        json.dumps(segs), encoding="utf-8"
    )

    # 3. cut (ffmpeg backend)
    cut_path = cut.cut_video(video, segs, cfg, rec.work_dir / "cut")

    # 4. voiceover (optional)
    vo_path = None
    if voiceover_script:
        vo_path = voiceover.generate_voiceover(
            voiceover_script, cfg, rec.work_dir / "voiceover"
        )

    # 5. music (optional)
    music_track = None
    if not skip_music:
        music_track = music.pick_track(Path(cfg.music_root).expanduser())

    # 6. assemble picture+audio: ffmpeg OR libopenshot
    srt_path = captions.words_to_srt(
        edl.load_words(words_json),
        rec.work_dir / "captions" / "captions.srt",
    )
    if cfg.pipeline.render_backend == "openshot" and music_track is not None:
        from .stages import openshot

        master = openshot.render_openshot(
            video, segs, cfg, rec.out_dir,
            voiceover=vo_path, music=music_track,
        )
    else:
        music_path = cut_path
        if music_track is not None:
            music_path = music.add_music_bed(
                cut_path, vo_path, music_track, cfg, rec.work_dir / "music"
            )
        cap_path = music_path
        if not skip_burn:
            cap_path = captions.burn_captions(
                music_path, srt_path, rec.work_dir / "captions"
            )
        master = render.render_master(cap_path, rec.out_dir, cfg)
    artifacts = {"master": master}
    if cfg.pipeline.make_vertical:
        artifacts["vertical"] = render.render_vertical(master, rec.out_dir)

    # qc + manifest + opencut handoff
    artifacts["contact_sheet"] = contact_sheet(master, rec.out_dir)
    artifacts["captions"] = srt_path
    write_manifest(rec, artifacts, cfg, {"probe": probe(master)["format"]})
    try:
        oc = build_opencut(rec, artifacts)
        if oc is not None:
            artifacts["opencut"] = oc
    except Exception as exc:  # OpenCut is a nicety; never block the render
        print(f"opencut handoff skipped: {exc}")
    return artifacts
