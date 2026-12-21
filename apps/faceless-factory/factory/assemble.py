#!/usr/bin/env python3
"""Assemble a project's final video.

  python3 factory/assemble.py projects/<slug> [--skip-tts] [--email-size-mb 24]

Reads projects/<slug>/project.json  ({"voice","speed","aspect","motion", ...})
      projects/<slug>/production/scenes.json  ([{"id":"s001","text":"..."}, ...])
      projects/<slug>/scenes/<id>.png
Writes build/ (audio, clips) and output/: final.mp4 (master), final_email.mp4 (<= email size), captions.srt, script.txt
"""

import argparse
import concurrent.futures as cf
import json
import pathlib
import re
import subprocess
import wave

ROOT = pathlib.Path(__file__).resolve().parent.parent
ap = argparse.ArgumentParser()
ap.add_argument("project")
ap.add_argument("--skip-tts", action="store_true")
ap.add_argument("--email-size-mb", type=float, default=24.0)
a = ap.parse_args()
P = pathlib.Path(a.project).resolve()
cfg = {"voice": "am_michael", "speed": 1.05, "aspect": "16:9", "motion": "zoom", "pad": 0.35}
if (P / "project.json").exists():
    cfg.update(json.loads((P / "project.json").read_text()))
W, H = (1920, 1080) if cfg["aspect"] == "16:9" else (1080, 1920)
scenes = json.loads((P / "production/scenes.json").read_text())
aud, clips, padded, out = P / "build/audio", P / "build/clips", P / "build/padded", P / "output"
for d in (aud, clips, padded, out):
    d.mkdir(parents=True, exist_ok=True)
PAD = cfg["pad"]
missing = [s["id"] for s in scenes if not (P / "scenes" / f"{s['id']}.png").exists()]
if missing:
    raise SystemExit(f"missing scene images: {missing}")

# 1. narration per scene (Kokoro, local)
if not a.skip_tts:
    todo = [s for s in scenes if not (aud / f"{s['id']}.wav").exists() or s.get("_dirty")]
    if todo:
        lines = "".join(f"{aud}/{s['id']}.wav\t{' '.join(s['text'].split())}\n" for s in todo)
        subprocess.run(
            [str(ROOT / "tts/venv/bin/python"), str(ROOT / "tts/say.py"), cfg["voice"], str(cfg["speed"])],
            input=lines,
            text=True,
            check=True,
        )


def wav_dur(p):
    with wave.open(str(p)) as w:
        return w.getnframes() / w.getframerate()


# 2. one clip per scene: gentle zoom in/out (rendered from a 2x upscale so zoompan doesn't jitter)
def clip(i, s):
    n = int(round((wav_dur(aud / f"{s['id']}.wav") + PAD) * 30))
    o = clips / f"{s['id']}.mp4"
    if cfg["motion"] == "zoom":
        z = f"1+0.06*on/{n}" if i % 2 == 0 else f"1.06-0.06*on/{n}"
        vf = (
            f"scale={W * 2}:{H * 2},zoompan=z='{z}'"
            f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={n}:s={W}x{H}:fps=30,format=yuv420p"
        )
    else:
        vf = f"scale={W}:{H},fps=30,format=yuv420p"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-loop",
            "1",
            "-i",
            str(P / "scenes" / f"{s['id']}.png"),
            "-vf",
            vf,
            "-frames:v",
            str(n),
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-tune",
            "stillimage",
            str(o),
        ],
        check=True,
    )
    return s["id"], n / 30


with cf.ThreadPoolExecutor(6) as ex:
    durs = dict(ex.map(lambda t: clip(*t), enumerate(scenes)))

# 3. narration track padded to each clip's exact length, then mux
for s in scenes:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(aud / f"{s['id']}.wav"),
            "-af",
            f"apad=whole_dur={durs[s['id']]}",
            "-ar",
            "24000",
            "-ac",
            "1",
            str(padded / f"{s['id']}.wav"),
        ],
        check=True,
    )
(P / "build/audio_list.txt").write_text("".join(f"file '{padded}/{s['id']}.wav'\n" for s in scenes))
(P / "build/video_list.txt").write_text("".join(f"file '{clips}/{s['id']}.mp4'\n" for s in scenes))
subprocess.run(
    [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(P / "build/audio_list.txt"),
        str(P / "build/narration.wav"),
    ],
    check=True,
)
subprocess.run(
    [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(P / "build/video_list.txt"),
        "-c",
        "copy",
        str(P / "build/video_only.mp4"),
    ],
    check=True,
)
music = cfg.get("music")  # optional path to a royalty-free bed; ducked under narration
master = out / "final.mp4"
if music and pathlib.Path(music).exists():
    af = (
        "[1:a]loudnorm=I=-16:TP=-1.5:LRA=11[v];[2:a]volume=0.12,aloop=loop=-1:size=2e9[m];"
        "[v][m]amix=inputs=2:duration=first:dropout_transition=0[a]"
    )
    cmd = ["-i", str(P / "build/narration.wav"), "-i", music, "-filter_complex", af, "-map", "0:v", "-map", "[a]"]
else:
    cmd = ["-i", str(P / "build/narration.wav"), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
subprocess.run(
    [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-i",
        str(P / "build/video_only.mp4"),
        *cmd,
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "160k",
        "-shortest",
        "-movflags",
        "+faststart",
        str(master),
    ],
    check=True,
)
total = sum(durs.values())

# 4. email-sized copy (Gmail attachment limit is 25 MB)
mb = master.stat().st_size / 1e6
email = out / "final_email.mp4"
if mb <= a.email_size_mb:
    email.write_bytes(master.read_bytes())
else:
    vk = max(int((a.email_size_mb * 8e6 * 0.95) / total / 1000) - 96, 150)
    small = "1280:720" if cfg["aspect"] == "16:9" else "720:1280"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-i",
            str(master),
            "-vf",
            f"scale={small}",
            "-c:v",
            "libx264",
            "-b:v",
            f"{vk}k",
            "-maxrate",
            f"{int(vk * 1.5)}k",
            "-bufsize",
            f"{vk * 3}k",
            "-preset",
            "slow",
            "-tune",
            "stillimage",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(email),
        ],
        check=True,
    )


# 5. captions + plain script
def ts(t):
    h, r = divmod(t, 3600)
    m, s_ = divmod(r, 60)
    ms = int(round((s_ % 1) * 1000))
    return f"{int(h):02d}:{int(m):02d}:{int(s_):02d},{min(ms, 999):03d}"


cues, t0 = [], 0.0
for s in scenes:
    spoken = durs[s["id"]] - PAD
    sents = [x for x in re.split(r"(?<=[.!?])\s+", " ".join(s["text"].split())) if x]
    tot = sum(len(x) for x in sents) or 1
    t = t0
    for x in sents:
        d = spoken * len(x) / tot
        cues.append((t, t + d, x))
        t += d
    t0 += durs[s["id"]]
(out / "captions.srt").write_text("".join(f"{i}\n{ts(b)} --> {ts(e)}\n{x}\n\n" for i, (b, e, x) in enumerate(cues, 1)))
(out / "script.txt").write_text("\n\n".join(" ".join(s["text"].split()) for s in scenes) + "\n")
print(
    json.dumps(
        {
            "master": str(master),
            "email": str(email),
            "minutes": round(total / 60, 2),
            "scenes": len(scenes),
            "master_mb": round(mb, 1),
            "email_mb": round(email.stat().st_size / 1e6, 1),
        }
    )
)
