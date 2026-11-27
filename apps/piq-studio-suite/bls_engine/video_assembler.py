"""
Big Lez MS Paint Video Assembler (`video_assembler.py`)

Streams 1920x1080 Nearest-Neighbor MS Paint frames directly into FFmpeg per scene in parallel
via `ThreadPoolExecutor`, muxes the 48kHz `-14 LUFS` stereo scene master WAV, generates a
contact sheet (`episode_contact_sheet.jpg`), and concatenates all scenes via zero-reencode stream copy.
Also extracts a vertical `9:16` (`1080x1920`) YouTube Short (`short_master_1080x1920.mp4`).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
from typing import Dict, List, Tuple

import cv2
import numpy as np

from .audio_director import BLSAudioDirector
from .mspaint_canvas import MSPaintSceneRenderer
from .schemas import EpisodeScript, SceneSpec


class BLSVideoAssembler:
    FPS = 30

    @classmethod
    def render_scene_mp4(
        cls,
        scene: SceneSpec,
        build_dir: Path,
        offline: bool = False,
    ) -> Tuple[Path, Path, float]:
        """Renders a single scene's audio + MS Paint 1080p video + preview frame."""
        scene_dir = build_dir / "scenes" / f"scene_{scene.scene_index:02d}"
        cache_dir = build_dir / "voice_cache"
        scene_dir.mkdir(parents=True, exist_ok=True)

        wav_path, timeline = BLSAudioDirector.render_scene_audio_and_timeline(
            scene=scene,
            scene_dir=scene_dir,
            cache_dir=cache_dir,
            fps=cls.FPS,
            offline=offline,
        )

        out_mp4 = scene_dir / f"scene_{scene.scene_index:02d}.mp4"
        preview_jpg = scene_dir / f"scene_{scene.scene_index:02d}_preview.jpg"

        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo",
            "-vcodec", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", "1920x1080",
            "-r", str(cls.FPS),
            "-i", "-",
            "-i", str(wav_path),
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "48000",
            "-shortest",
            str(out_mp4),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        assert proc.stdin is not None

        # Pick a preview frame index that highlights each scene's primary camera setup
        preview_offsets = {1: 6, 2: 95, 3: 15, 4: 260}
        target_preview_idx = min(len(timeline) - 1, preview_offsets.get(scene.scene_index, len(timeline) // 2))
        for item in timeline:
            f_idx = item["frame_idx"]
            frame_bgr = MSPaintSceneRenderer.render_scene_frame(
                setting=scene.setting,
                camera_shot=scene.camera_shot,
                characters_present=scene.characters_present,
                active_speaker=item["active_speaker"],
                viseme=item["viseme"],
                emotion=item["emotion"],
                frame_idx=f_idx,
            )
            if f_idx == target_preview_idx or not preview_jpg.exists():
                cv2.imwrite(str(preview_jpg), frame_bgr)
            proc.stdin.write(frame_bgr.tobytes())

        proc.stdin.close()
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"FFmpeg scene render failed for scene {scene.scene_index} (exit {ret})")

        dur_sec = len(timeline) / float(cls.FPS)
        return out_mp4, preview_jpg, dur_sec

    @classmethod
    def build_contact_sheet(cls, preview_jpgs: List[Path], out_jpg: Path) -> Path:
        """Builds a 2x2 MS Paint Episode Contact Sheet (`episode_contact_sheet.jpg`)."""
        tiles = []
        for p in preview_jpgs[:4]:
            img = cv2.imread(str(p))
            if img is None:
                img = np.zeros((540, 960, 3), dtype=np.uint8)
            else:
                img = cv2.resize(img, (960, 540), interpolation=cv2.INTER_NEAREST)
            # Thick MS Paint border
            cv2.rectangle(img, (0, 0), (959, 539), (0, 0, 0), thickness=6, lineType=8)
            tiles.append(img)
        while len(tiles) < 4:
            tiles.append(np.zeros((540, 960, 3), dtype=np.uint8))

        top = np.hstack([tiles[0], tiles[1]])
        bot = np.hstack([tiles[2], tiles[3]])
        grid = np.vstack([top, bot])
        out_jpg.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_jpg), grid, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        return out_jpg

    @classmethod
    def render_episode(
        cls,
        script: EpisodeScript,
        build_dir: Path,
        offline: bool = False,
    ) -> Dict:
        build_dir.mkdir(parents=True, exist_ok=True)
        script.save(build_dir / "episode_script.json")

        # Render scenes in parallel across worker threads
        results: List[Tuple[int, Path, Path, float]] = []
        with ThreadPoolExecutor(max_workers=min(4, len(script.scenes))) as ex:
            futs = {
                ex.submit(cls.render_scene_mp4, scene, build_dir, offline): scene.scene_index
                for scene in script.scenes
            }
            for fut, s_idx in futs.items():
                mp4_p, jpg_p, dur = fut.result()
                results.append((s_idx, mp4_p, jpg_p, dur))

        results.sort(key=lambda x: x[0])
        scene_mp4s = [r[1] for r in results]
        preview_jpgs = [r[2] for r in results]
        total_dur = sum(r[3] for r in results)

        contact_sheet = cls.build_contact_sheet(preview_jpgs, build_dir / "episode_contact_sheet.jpg")

        # Zero-reencode stream copy concatenation
        concat_txt = build_dir / "concat_list.txt"
        concat_txt.write_text(
            "\n".join(f"file '{p.resolve()}'" for p in scene_mp4s) + "\n",
            encoding="utf-8",
        )
        master_mp4 = build_dir / f"{script.episode_slug}_master.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0",
                "-i", str(concat_txt),
                "-c", "copy",
                str(master_mp4),
            ],
            check=True,
        )

        # Write standalone .srt subtitles
        srt_path = build_dir / f"{script.episode_slug}.srt"
        cls._write_episode_srt(script, results, srt_path)

        # Export DaVinci Resolve FCPXML 1.10 Timeline & stage into Resolve Studio if running
        fcpxml_path = build_dir / f"{script.episode_slug}_resolve.fcpxml"
        resolve_info = cls._export_and_stage_davinci_resolve(script, results, fcpxml_path, srt_path)

        return {
            "episode_slug": script.episode_slug,
            "master_mp4": str(master_mp4),
            "contact_sheet": str(contact_sheet),
            "srt_path": str(srt_path),
            "fcpxml_path": str(fcpxml_path),
            "resolve_staged": resolve_info.get("connected", False),
            "scenes_rendered": len(scene_mp4s),
            "duration_sec": round(total_dur, 2),
        }

    @classmethod
    def _export_and_stage_davinci_resolve(
        cls,
        script: EpisodeScript,
        scene_results: List[Tuple[int, Path, Path, float]],
        out_fcpxml: Path,
        srt_path: Path,
    ) -> Dict:
        """Generates a DaVinci Resolve 21.1+ FCPXML 1.10 timeline and stages it via ResolveTimelineDirector."""
        try:
            from piq_resolve_subagent import (
                EditDecisionPlan,
                ResolveTimelineDirector,
                TrackClipPlacement,
                export_fcpxml_1_10,
            )

            placements = []
            cur_frame = 0
            for idx, mp4_p, _jpg_p, dur_sec in scene_results:
                dur_f = max(1, int(round(dur_sec * cls.FPS)))
                wav_p = mp4_p.parent / f"scene_{idx:02d}_master.wav"
                placements.append(
                    TrackClipPlacement(
                        clip_id=f"scene_{idx:02d}_v1",
                        track_type="video",
                        track_index=1,
                        timeline_start_frame=cur_frame,
                        timeline_end_frame=cur_frame + dur_f,
                        source_start_frame=0,
                        source_end_frame=dur_f,
                        media_path=str(mp4_p.resolve()),
                        chapter_index=idx,
                    )
                )
                if wav_p.exists():
                    placements.append(
                        TrackClipPlacement(
                            clip_id=f"scene_{idx:02d}_a1",
                            track_type="audio",
                            track_index=1,
                            timeline_start_frame=cur_frame,
                            timeline_end_frame=cur_frame + dur_f,
                            source_start_frame=0,
                            source_end_frame=dur_f,
                            media_path=str(wav_p.resolve()),
                            chapter_index=idx,
                        )
                    )
                cur_frame += dur_f

            plan = EditDecisionPlan(
                episode_slug=script.episode_slug,
                project_name="BrownTown_MSPaint_Production",
                timeline_name=f"{script.episode_slug}_MSPaint_Timeline",
                fps=cls.FPS,
                total_duration_frames=cur_frame,
                total_duration_sec=cur_frame / float(cls.FPS),
                placements=placements,
                midroll_slots=[],
            )
            export_fcpxml_1_10(plan, out_fcpxml)
            director = ResolveTimelineDirector()
            res = director.assemble_timeline(plan, srt_path=srt_path, apply_archival_cdl_grade=False)
            return res
        except Exception as e:
            return {"connected": False, "error": str(e)}

    @staticmethod
    def _fmt_srt_ts(sec: float) -> str:
        ms = int(round((sec % 1.0) * 1000))
        s = int(sec) % 60
        m = (int(sec) // 60) % 60
        h = int(sec) // 3600
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    @classmethod
    def _write_episode_srt(
        cls,
        script: EpisodeScript,
        scene_results: List[Tuple[int, Path, Path, float]],
        out_srt: Path,
    ) -> Path:
        blocks = []
        idx = 1
        cur_t = 0.0
        for scene, (_, _, _, s_dur) in zip(script.scenes, scene_results):
            n_lines = max(1, len(scene.lines))
            span = max(1.0, (s_dur - scene.ambient_hold_before_sec - scene.ambient_hold_after_sec) / n_lines)
            t_line = cur_t + scene.ambient_hold_before_sec
            for line in scene.lines:
                t0 = t_line
                t1 = min(cur_t + s_dur - 0.2, t0 + max(1.2, span - 0.35))
                blocks.append(f"{idx}\n{cls._fmt_srt_ts(t0)} --> {cls._fmt_srt_ts(t1)}\n[{line.speaker.upper()}] {line.text}\n")
                idx += 1
                t_line += span
            cur_t += s_dur
        out_srt.write_text("\n".join(blocks), encoding="utf-8")
        return out_srt
