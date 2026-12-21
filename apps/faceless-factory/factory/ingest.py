#!/usr/bin/env python3
"""Ingest a reference video for reverse-engineering.

  python3 factory/ingest.py <youtube-url> <out_dir> [--every 15] [--whisper-model base.en]

Produces in <out_dir>:
  meta.json            title, channel, views, subs, duration, description, tags
  source.mp4           <=720p download
  transcript/audio.*   Whisper transcript (txt, srt, json, ...)
  frames/f_###.jpg     one frame every --every seconds (640px wide)
  sheet_##.jpg         contact sheets (24 frames each) for quick visual review
  stats.json           duration, scene-cut count, avg shot length, words/minute
  reference.pdf        frames + the narration spoken during each frame window
"""

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
YTDLP = shutil.which("yt-dlp", path=os.path.expanduser("~/Library/Python/3.14/bin") + os.pathsep + os.environ["PATH"])


def run(cmd, **kw):
    print("+", " ".join(map(str, cmd))[:160], flush=True)
    return subprocess.run(cmd, check=True, **kw)


def make_contact_sheets(out):
    frames = sorted((out / "frames").glob("f_*.jpg"))
    # ImageMagick can require a default font even for a montage without labels.
    font = HERE.parents[2] / "src/video_studio/assets/fonts/DejaVuSans-Bold.ttf"
    font_args = ["-font", str(font)] if font.is_file() else []
    for i in range(0, len(frames), 24):
        sheet = out / f"sheet_{i // 24 + 1:02d}.jpg"
        if sheet.is_file():
            continue
        run(
            [
                "magick",
                "montage",
                *font_args,
                *map(str, frames[i : i + 24]),
                "-tile",
                "6x4",
                "-geometry",
                "320x180+2+2",
                str(sheet),
            ]
        )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("out")
    ap.add_argument("--every", type=int, default=15)
    ap.add_argument("--whisper-model", default="base.en")
    a = ap.parse_args()
    out = pathlib.Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)

    # 1. metadata
    if not (out / "meta.json").exists():
        r = subprocess.run([YTDLP, "--no-playlist", "-J", a.url], capture_output=True, text=True, check=True)
        d = json.loads(r.stdout)
        keep = {
            k: d.get(k)
            for k in [
                "id",
                "title",
                "channel",
                "channel_url",
                "channel_follower_count",
                "view_count",
                "like_count",
                "comment_count",
                "duration",
                "upload_date",
                "description",
                "tags",
                "categories",
                "thumbnail",
                "webpage_url",
            ]
        }
        (out / "meta.json").write_text(json.dumps(keep, indent=2))
    meta = json.loads((out / "meta.json").read_text())

    # 2. video
    if not (out / "source.mp4").exists():
        run(
            [
                YTDLP,
                "--no-playlist",
                "-f",
                "bv*[height<=720]+ba/b[height<=720]/b",
                "--merge-output-format",
                "mp4",
                "-o",
                str(out / "source.mp4"),
                a.url,
            ]
        )
        if meta.get("thumbnail"):
            subprocess.run(
                [
                    YTDLP,
                    "--no-playlist",
                    "--skip-download",
                    "--write-thumbnail",
                    "--convert-thumbnails",
                    "jpg",
                    "-o",
                    str(out / "thumbnail"),
                    a.url,
                ],
                check=False,
            )

    # 3. transcript
    if not (out / "transcript/audio.json").exists():
        run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(out / "source.mp4"),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                str(out / "audio.wav"),
            ]
        )
        env = dict(os.environ, KMP_DUPLICATE_LIB_OK="TRUE")
        run(
            [
                "whisper",
                str(out / "audio.wav"),
                "--model",
                a.whisper_model,
                "--language",
                "en",
                "--output_format",
                "all",
                "--output_dir",
                str(out / "transcript"),
                "--fp16",
                "False",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
        )

    # 4. frames + contact sheets
    fr = out / "frames"
    if not fr.exists():
        fr.mkdir()
        run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-i",
                str(out / "source.mp4"),
                "-vf",
                f"fps=1/{a.every},scale=640:-2",
                "-q:v",
                "3",
                str(fr / "f_%03d.jpg"),
            ]
        )
    make_contact_sheets(out)

    # 5. stats
    dur = float(
        subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(out / "source.mp4")],
            capture_output=True,
            text=True,
        ).stdout
    )
    cuts = subprocess.run(
        ["ffmpeg", "-i", str(out / "source.mp4"), "-vf", "select='gt(scene,0.3)',showinfo", "-an", "-f", "null", "-"],
        capture_output=True,
        text=True,
    ).stderr.count("pts_time")
    words = len((out / "transcript/audio.txt").read_text().split())
    w, h = (
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0",
                str(out / "source.mp4"),
            ],
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split(",")[:2]
    )
    stats = {
        "duration_s": round(dur, 1),
        "width": int(w),
        "height": int(h),
        "aspect": "9:16" if int(h) > int(w) else "16:9",
        "scene_cuts": cuts,
        "avg_shot_s": round(dur / max(cuts, 1), 2),
        "words": words,
        "wpm": round(words / (dur / 60), 1),
    }
    (out / "stats.json").write_text(json.dumps(stats, indent=2))
    print(stats)

    # 6. pdf
    run([sys.executable, str(HERE / "make_pdf.py"), str(out), str(out / "reference.pdf"), "--every", str(a.every)])


if __name__ == "__main__":
    main()
