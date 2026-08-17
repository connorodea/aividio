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

    # 3. cut
    cut_path = cut.cut_video(video, segs, cfg, rec.work_dir / "cut")

    # 4. voiceover (optional)
    vo_path = None
    if voiceover_script:
        vo_path = voiceover.generate_voiceover(
            voiceover_script, cfg, rec.work_dir / "voiceover"
        )

    # 5. music
    music_path = cut_path
    if not skip_music:
        track = music.pick_track(Path(cfg.music_root).expanduser())
        if track is not None:
            music_path = music.add_music_bed(
                cut_path, vo_path, track, cfg, rec.work_dir / "music"
            )

    # 6. captions
    cap_path = music_path
    srt_path = None
    if not skip_burn:
        srt_path = captions.words_to_srt(
            edl.load_words(words_json),
            rec.work_dir / "captions" / "captions.srt",
        )
        cap_path = captions.burn_captions(
            music_path, srt_path, rec.work_dir / "captions"
        )

    # 7. render
    master = render.render_master(cap_path, rec.out_dir, cfg)
    artifacts = {"master": master}
    if cfg.pipeline.make_vertical:
        artifacts["vertical"] = render.render_vertical(master, rec.out_dir)

    # 8. qc + manifest + opencut handoff
    artifacts["contact_sheet"] = contact_sheet(master, rec.out_dir)
    if srt_path is not None:
        artifacts["captions"] = srt_path
    write_manifest(rec, artifacts, cfg, {"probe": probe(master)["format"]})
    try:
        oc = build_opencut(rec, artifacts)
        if oc is not None:
            artifacts["opencut"] = oc
    except Exception as exc:  # OpenCut is a nicety; never block the render
        print(f"opencut handoff skipped: {exc}")
    return artifacts
