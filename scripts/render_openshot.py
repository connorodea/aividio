#!/usr/bin/env python3.14
"""Render an AutoCut timeline via libopenshot.

Reads a JSON job spec from stdin (or a file path), builds a Timeline with the
source clip cut to the EDL keep-segments, optional voiceover + music tracks,
and renders with FFmpegWriter. Also emits an OpenShot .osp project for GUI
editing when --osp is given.

Job spec (JSON):
{
  "source": "/path/to/raw.mov",
  "segments": [[start_s, end_s], ...],
  "voiceover": "/path/vo.mp3" | null,
  "music": "/path/music.wav" | null,
  "fps": 30,
  "width": 1920,
  "height": 1080,
  "out": "/path/out/master.mp4",
  "osp_out": "/path/out/project.osp" | null
}

Requires Python 3.14 (the SWIG bindings are 3.14-ABI specific).
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, "/opt/homebrew/python")
os.environ.setdefault("DYLD_LIBRARY_PATH", "/opt/homebrew/lib")

from openshot import (  # noqa: E402
    Clip,
    FFmpegWriter,
    Fraction,
    LAYOUT_STEREO,
    Timeline,
)


def build_timeline(job: dict) -> tuple[Timeline, int]:
    """Build the timeline and return (timeline, total_frames).

    Retains strong references to every Clip on the returned object (`_clips`)
    so Python GC does not collect them before render finishes — the C++
    Timeline holds raw pointers and dereferencing a collected clip crashes.
    """
    fps = job.get("fps", 30)
    width = job.get("width", 1920)
    height = job.get("height", 1080)
    tl = Timeline(width, height, Fraction(fps, 1), 44100, 2, LAYOUT_STEREO)
    tl._clips = []  # keep alive

    segs = job["segments"]
    # picture: one clip per keep-segment, laid sequentially on the timeline
    cursor = 1  # timeline frame
    for s, e in segs:
        s_f = int(round(max(s, 0.0) * fps))
        e_f = int(round(max(e, 0.0) * fps))
        dur = max(e_f - s_f, 1)
        clip = Clip(job["source"])
        clip.Layer(0)
        clip.Position(cursor)
        clip.Start(s_f)
        clip.End(e_f)
        tl.AddClip(clip)
        tl._clips.append(clip)
        cursor += dur

    total = cursor - 1

    # voiceover on a higher layer
    if job.get("voiceover"):
        vo = Clip(job["voiceover"])
        vo.Layer(1)
        vo.Position(1.0)
        vo.Start(0)
        vo.End(int(round(_duration(job["voiceover"]) * fps)))
        tl.AddClip(vo)
        tl._clips.append(vo)

    # music on the top layer, spanning the whole cut
    if job.get("music"):
        mu = Clip(job["music"])
        mu.Layer(2)
        mu.Position(1.0)
        mu.Start(0)
        mu.End(total)
        tl.AddClip(mu)
        tl._clips.append(mu)

    return tl, total


def _duration(path: str) -> float:
    from openshot import FFmpegReader

    r = FFmpegReader(path)
    r.Open()
    d = r.info.duration
    r.Close()
    return d


def render(tl: Timeline, total: int, job: dict) -> None:
    fps = job.get("fps", 30)
    width = job.get("width", 1920)
    height = job.get("height", 1080)
    out = job["out"]
    if total <= 0:
        raise RuntimeError(f"timeline has no frames (total={total})")
    w = FFmpegWriter(out)
    w.SetVideoOptions(True, "libx264", Fraction(fps, 1), width, height,
                      Fraction(1, 1), False, False, 8_000_000)
    w.SetAudioOptions(True, "aac", 44100, 2, LAYOUT_STEREO, 192_000)
    w.Open()
    for n in range(1, total + 1):
        w.WriteFrame(tl.GetFrame(n))
    w.Close()


def write_osp(job: dict, total: int) -> None:
    """Write an OpenShot .osp project file (JSON) for GUI editing.

    Built directly from the job spec so it does not depend on the SWIG
    Json wrapper (not exported in this binding).
    """
    osp = job.get("osp_out")
    if not osp:
        return
    try:
        fps = job.get("fps", 30)
        width = job.get("width", 1920)
        height = job.get("height", 1080)
        clips = []
        cursor = 1
        for s, e in job["segments"]:
            s_f = int(round(max(s, 0.0) * fps))
            e_f = int(round(max(e, 0.0) * fps))
            dur = max(e_f - s_f, 1)
            clips.append({
                "position": cursor,
                "start": s_f,
                "end": e_f,
                "layer": 0,
                "file": job["source"],
                "name": f"cut-{cursor}",
            })
            cursor += dur
        if job.get("voiceover"):
            clips.append({
                "position": 1, "start": 0, "layer": 1,
                "file": job["voiceover"], "name": "voiceover",
            })
        if job.get("music"):
            clips.append({
                "position": 1, "start": 0, "layer": 2,
                "file": job["music"], "name": "music",
            })
        project = {
            "version": "0.2.1",
            "general": {
                "zoom": 5, "timeline_zoom": 0.5, "file_version": 3,
                "width": width, "height": height, "fps": fps,
            },
            "clips": clips,
        }
        with open(osp, "w") as fh:
            json.dump(project, fh, indent=2)
    except Exception as exc:  # OSP is a nicety; never block the render
        print(f"warning: osp write skipped: {exc}", file=sys.stderr)


def main() -> None:
    spec = sys.argv[1] if len(sys.argv) > 1 else "-"
    job = json.load(open(spec) if spec != "-" else sys.stdin)
    tl, total = build_timeline(job)
    render(tl, total, job)
    write_osp(job, total)
    print(json.dumps({"out": job["out"], "frames": total}))


if __name__ == "__main__":
    main()
