"""Bind an episode to the Moon in a Bowl composition and render reusable camera plates."""

import argparse
import hashlib
import itertools
import json
import math
import os
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from xml.etree import ElementTree as ET

from defusedxml.ElementTree import fromstring as parse_xml

from video_studio.edit_ops import Edl, Segment
from video_studio.studio.timeline_export import ExportSource, to_fcpxml
from video_studio.timeline import Timeline

FFMPEG = os.environ.get("FFMPEG_BINARY", "ffmpeg")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, data):
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def require(value, message):
    if not value:
        raise ValueError(message)


def frame_count(value):
    require(type(value) is int and value > 0, "Frame counts must be positive integers")
    return value


def bind(template, episode):
    require(
        template["version"] == 1 and episode["version"] == 1,
        "Unsupported template or binding version",
    )
    require(
        all(type(template["canvas"][k]) is int and template["canvas"][k] > 0 for k in ("width", "height", "fps")),
        "Invalid canvas",
    )
    require(
        0 < template["look"]["grain_opacity"] <= 1 and frame_count(template["look"]["grain_period_frames"]),
        "Invalid grain settings",
    )
    for field in ("transition_frames", "opening_fade_frames", "closing_fade_frames"):
        frame_count(template["transitions"][field])
    sections = {section["id"]: section for section in template["sections"]}
    require(len(sections) == len(template["sections"]), "Duplicate section ID in template")
    clips, signals = [], []
    at = 0
    for part_number, part in enumerate(episode["sections"], 1):
        section = sections[part["use"]]
        shots = section["shots"]
        total = frame_count(section["frames"])
        duration = frame_count(part.get("frames", total))
        overrides = part.get("cut_frames", {})
        require(set(overrides) <= {shot["id"] for shot in shots[1:]}, "Unknown cut override")
        starts = [overrides.get(shot["id"], round(Fraction(shot["at"] * duration, total))) for shot in shots]
        boundaries = [*starts, duration]
        require(
            starts[0] == 0
            and all(type(f) is int for f in boundaries)
            and all(b > a for a, b in itertools.pairwise(boundaries)),
            "Cuts must increase within a section",
        )
        label = part.get("label", section["id"])
        signals.append({"type": "section", "frame": at, "label": label})
        for shot, start, end in zip(shots, starts, boundaries[1:], strict=True):
            for point in (shot["camera"]["from"], shot["camera"]["to"]):
                require(
                    len(point) == 3
                    and all(type(n) in (int, float) and math.isfinite(n) for n in point)
                    and 1 <= point[0] <= 16
                    and all(0 <= n <= 1 for n in point[1:]),
                    "Invalid camera coordinates",
                )
            require(
                shot["transition"] in {"opening", "cut", "dissolve", "light"},
                "Unknown transition",
            )
            entry = {
                **shot,
                "section": part_number,
                "start": at + start,
                "frames": end - start,
            }
            if not clips:
                entry["transition"] = "opening"
            clips.append(entry)
            signals.append(
                {
                    "type": "shot",
                    "frame": entry["start"],
                    "label": shot["id"],
                    "transition": entry["transition"],
                }
            )
        for cue in part.get("cues", []):
            require(
                type(cue["frame"]) is int and 0 <= cue["frame"] < duration,
                "Cue falls outside its section",
            )
            signals.append({"type": "cue", "frame": at + cue["frame"], "label": cue["label"]})
        at += duration
    require(
        clips and isinstance(episode["title"], str) and episode["title"].strip(),
        "Select a section and title",
    )
    return clips, sorted(signals, key=lambda x: x["frame"]), at


def camera(image, coord, progress, w, h):
    import cv2
    import numpy as np

    ease = (1 - math.cos(math.pi * progress)) / 2
    first, last = coord["from"], coord["to"]
    zoom, x, y = (a + (b - a) * ease for a, b in zip(first, last, strict=True))
    h0, w0 = image.shape[:2]
    scale = max(w / w0, h / h0) * zoom
    matrix = np.array([[scale, 0, -(w0 * scale - w) * x], [0, scale, -(h0 * scale - h) * y]])
    return cv2.warpAffine(image, matrix, (w, h), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def make_plate(path, row, previous, files, look, style, w, h, fps, last):
    import cv2
    import numpy as np

    def artwork(shot):
        image = cv2.imread(str(files[shot["slot"]]))
        require(image is not None, f"Cannot open artwork for {shot['slot']}")
        return image

    pic = artwork(row)
    blend = row["transition"] in ("light", "dissolve") and previous is not None
    held = camera(artwork(previous), previous["camera"], 1, w, h) if blend else None
    burn = cv2.VideoCapture(str(files["burn"])) if row["transition"] == "light" else None
    if burn is not None:
        require(burn.isOpened(), "Cannot open the film burn plate")
    phase = row["start"] % look["grain_period_frames"]
    graph = (
        f"[0:v]format=gbrp,lut3d=file=look.cube:interp=tetrahedral,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p[base];"
        f"[1:v]trim=start_frame={phase},setpts=N/({fps}*TB),scale={w}:{h}:flags=area,format=yuv420p[g];"
        f"[base][g]blend=c0_mode=grainmerge:c0_opacity={look['grain_opacity']}:c1_expr=A:c2_expr=A[v]"
    )
    n = row["frames"]
    with tempfile.TemporaryDirectory(prefix="plate-", dir=path.parent) as scratch:
        work = Path(scratch)
        (work / "look.cube").symlink_to(files["lut"])
        output = work / "plate.mp4"
        args = [
            FFMPEG,
            "-v",
            "error",
            "-nostdin",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgr24",
            "-video_size",
            f"{w}x{h}",
            "-framerate",
            str(fps),
            "-i",
            "pipe:0",
            "-stream_loop",
            "-1",
            "-i",
            str(files["grain"]),
            "-filter_complex_threads",
            "2",
            "-filter_complex",
            graph,
            "-map",
            "[v]",
            "-frames:v",
            str(n),
            "-c:v",
            "libx264",
            "-threads",
            "3",
            "-preset",
            "veryfast",
            "-crf",
            "17",
            "-bf",
            "0",
            "-an",
            "-pix_fmt",
            "yuv420p",
            "-colorspace",
            "bt709",
            "-color_trc",
            "bt709",
            "-color_primaries",
            "bt709",
            "-video_track_timescale",
            str(fps * 1000),
            str(output),
        ]
        with subprocess.Popen(args, cwd=work, stdin=subprocess.PIPE) as proc:
            try:
                for i in range(n):
                    frame = camera(pic, row["camera"], i / max(1, n - 1), w, h)
                    fade = min(style["transition_frames"], n)
                    if held is not None and i < fade:
                        k = (1 - math.cos(math.pi * (i + 1) / fade)) / 2
                        frame = cv2.addWeighted(held, 1 - k, frame, k, 0)
                        if burn is not None:
                            ok, light = burn.read()
                            require(ok, "Film burn ended during its cue")
                            light = cv2.resize(light, (w, h)).astype(np.float32) / 255
                            gain = style["burn_opacity"] * math.sin(math.pi * (i + 1) / (fade + 1))
                            frame = np.rint(frame + (255 - frame) * light * gain).astype(np.uint8)
                    opacity = 1.0
                    if row["start"] == 0:
                        opacity = min(1, (i + 1) / min(n, style["opening_fade_frames"]))
                    if last:
                        opacity = min(
                            opacity,
                            (n - 1 - i) / max(1, min(n, style["closing_fade_frames"]) - 1),
                        )
                    if opacity < 1:
                        frame = cv2.convertScaleAbs(frame, alpha=opacity)
                    proc.stdin.write(frame.tobytes())
            finally:
                proc.stdin.close()
                if burn is not None:
                    burn.release()
            if proc.wait():
                raise RuntimeError("Camera plate encoder failed")
        count = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=nb_frames",
                "-of",
                "default=nw=1:nk=1",
                str(output),
            ],
            text=True,
        )
        require(int(count.strip()) == n, "Encoded camera plate has the wrong frame count")
        os.replace(output, path)


def write_edit(job, target, episode, template, clips, signals, frames, mix):
    fps = template["canvas"]["fps"]
    w, h = (template["canvas"][k] for k in ("width", "height"))

    def ms(f):
        return round(Fraction(1000 * f, fps))

    def seconds(f):
        return f"{f}/{fps}s" if f else "0s"

    total = ms(frames)
    title = episode["title"]
    assets, items = [], []
    for i, row in enumerate(clips):
        rel = f"plates/{i:03}.mp4"
        asset_id = f"shot-{i:03}"
        assets.append(
            {
                "id": asset_id,
                "kind": "video",
                "path": rel,
                "sha256": row["plate_sha256"],
                "provenance": {
                    "source": row["slot"],
                    "license": episode["assets"][row["slot"]]["license"],
                },
            }
        )
        start, end = row["start"], row["start"] + row["frames"]
        items.append(
            {
                "type": "visual",
                "asset_id": asset_id,
                "start_ms": ms(start),
                "duration_ms": ms(end) - ms(start),
                "motion": "none",
            }
        )
        duration = ms(row["frames"])
        source = ExportSource(row["id"], str(target / rel), duration, w, h, fps, False)
        edl = Edl(duration, (Segment(0, duration, 0),), ())
        doc = parse_xml(to_fcpxml(edl, source, name=title))
        asset = doc.find("./resources/asset")
        clip = doc.find(".//spine/asset-clip")
        if i == 0:
            root = doc
            resources, sequence = root.find("./resources"), root.find(".//sequence")
            spine = sequence.find("spine")
            resources.remove(asset)
            spine.remove(clip)
            sequence.set("duration", seconds(frames))
        asset.set("id", asset_id)
        resources.append(asset)
        clip.set("ref", asset_id)
        clip.set("offset", seconds(start))
        clip.set("duration", seconds(row["frames"]))
        spine.append(clip)
        for cue in (c for c in signals if start <= c["frame"] < end):
            ET.SubElement(
                clip,
                "marker",
                start=seconds(cue["frame"] - start),
                duration=seconds(1),
                value=cue["label"],
            )
    if mix is not None:
        source, channels, sample_rate = mix
        rel = "audio" + source.suffix.lower()
        link(source, job / rel)
        assets.append(
            {
                "id": "mix",
                "kind": "audio",
                "path": rel,
                "sha256": digest(source),
                "provenance": {
                    "source": "Episode sound mix",
                    "license": episode["assets"]["mix"]["license"],
                },
            }
        )
        items.append({"type": "audio", "asset_id": "mix", "start_ms": 0, "duration_ms": total})
        sequence.set("audioLayout", {1: "mono", 2: "stereo"}.get(channels, "surround"))
        sequence.set("audioRate", "48k")
        track = ET.SubElement(
            resources,
            "asset",
            id="mix",
            name="Episode sound mix",
            start="0s",
            duration=seconds(frames),
            hasVideo="0",
            hasAudio="1",
            audioSources="1",
            audioChannels=str(channels),
            audioRate=str(sample_rate),
        )
        ET.SubElement(track, "media-rep", kind="original-media", src=(target / rel).as_uri())
        sound = ET.Element(
            "asset-clip",
            ref="mix",
            name="Episode sound mix",
            lane="-1",
            offset="0s",
            start="0s",
            duration=seconds(frames),
            audioRole="dialogue",
        )
        spine[0].insert(0, sound)
    layout = template["typography"]
    captions = episode.get("captions", [])
    for cap in captions:
        require(
            type(cap["start"]) is int and type(cap["end"]) is int and 0 <= cap["start"] < cap["end"] <= frames,
            "Caption must fit inside the output",
        )
        items.append(
            {
                "type": "caption",
                "text": cap["text"],
                "start_ms": ms(cap["start"]),
                "duration_ms": ms(cap["end"]) - ms(cap["start"]),
            }
        )
    timeline = Timeline.model_validate(
        {
            "width": w,
            "height": h,
            "fps": fps,
            "duration_ms": total,
            "assets": assets,
            "items": items,
            "caption_style": layout["studio_caption"],
        }
    )
    (job / "timeline.json").write_text(timeline.model_dump_json(indent=2), encoding="utf-8")
    ET.indent(root)
    (job / "edit.fcpxml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n' + ET.tostring(root, encoding="unicode") + "\n",
        encoding="utf-8",
    )

    def ass_time(f):
        cs = round(Fraction(f * 100, fps))
        return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"

    def safe(text):
        require(
            isinstance(text, str) and not any(k in text for k in "{}\\\r"),
            "Unsupported subtitle control character",
        )
        return text.replace("\n", r"\N")

    def srt_time(f):
        t = ms(f)
        return f"{t // 3600000:02}:{t // 60000 % 60:02}:{t // 1000 % 60:02},{t % 1000:03}"

    header = layout["ass_header"]
    events = []
    opening = layout["title"]
    a, b = min(opening["in_frame"], frames), min(opening["out_frame"], frames)
    if a < b:
        for style, key in [("Series", "series"), ("Title", "title")]:
            x, y = opening[key + "_xy"]
            text = template["name"] if key == "series" else title
            events.append(
                f"Dialogue: 0,{ass_time(a)},{ass_time(b)},{style},,0,0,0,,"
                + r"{\pos("
                + f"{x},{y})"
                + r"\fad(360,450)}"
                + safe(text)
            )
    subtitles = []
    for i, c in enumerate(captions, 1):
        events.append(f"Dialogue: 1,{ass_time(c['start'])},{ass_time(c['end'])},Essay,,0,0,0,,{safe(c['text'])}")
        subtitles.append(f"{i}\n{srt_time(c['start'])} --> {srt_time(c['end'])}\n{c['text']}\n")
    (job / "titles.ass").write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    (job / "captions.srt").write_text("\n".join(subtitles), encoding="utf-8")


def link(source, target):
    try:
        os.link(source, target)
    except OSError:
        shutil.copyfile(source, target)


def build(args):
    template = load(args.template)
    episode = load(args.episode)
    clips, signals, frames = bind(template, episode)
    fps, w, h = (template["canvas"][k] for k in ("fps", "width", "height"))
    root = (args.episode.parent / episode.get("asset_root", ".")).resolve()
    library = {}
    if episode.get("library"):
        path = (args.episode.parent / episode["library"]).resolve(strict=True)
        lib = load(path)
        require(lib["version"] == 1, "Unsupported asset library version")
        library_root = (path.parent / lib.get("asset_root", ".")).resolve()
        library = {
            name: {**rec, "path": str((library_root / rec["path"]).resolve())} for name, rec in lib["assets"].items()
        }
    assets = {**library, **episode.get("assets", {})}
    substitutions = {slot: assets[other] for slot, other in episode.get("bind", {}).items()}
    assets.update(substitutions)
    episode["assets"] = assets
    slots = {r["slot"] for r in clips} | {"lut", "grain"}
    if any(r["transition"] == "light" for r in clips):
        slots.add("burn")
    if episode.get("use_mix", False):
        slots.add("mix")
    files, fingerprints = {}, {}
    for slot in sorted(slots):
        record = assets.get(slot)
        require(
            isinstance(record, dict) and record.get("license") and record.get("path"),
            f"Missing asset or license for {slot}",
        )
        p = (root / record["path"]).resolve(strict=True)
        require(p.is_file(), f"Expected a media file for {slot}")
        fingerprints[slot] = digest(p)
        if record.get("sha256"):
            require(record["sha256"] == fingerprints[slot], f"Asset changed for {slot}")
        files[slot] = p
    mix = None
    if "mix" in files:
        probe = json.loads(
            subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", files["mix"]])
        )
        audio = next((x for x in probe["streams"] if x["codec_type"] == "audio"), None)
        require(
            audio and float(audio["duration"]) + 0.5 / fps >= frames / fps,
            "The episode mix is shorter than the timeline",
        )
        channels = int(audio.get("channels") or 0)
        sample_rate = int(audio.get("sample_rate") or 0)
        require(channels > 0 and sample_rate > 0, "The episode mix needs a channel count and sample rate")
        mix = (files["mix"], channels, sample_rate)
    target, cache = args.out.resolve(), args.cache.resolve()
    require(not target.exists(), f"Output already exists: {target}")
    cache.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    engine = digest(Path(__file__))
    with tempfile.TemporaryDirectory(prefix="episode-", dir=target.parent) as scratch:
        job = Path(scratch) / "project"
        (job / "plates").mkdir(parents=True)
        for i, row in enumerate(clips):
            previous = clips[i - 1] if i else None
            use_prior = previous is not None and row["transition"] in (
                "light",
                "dissolve",
            )
            influences = {key: fingerprints[key] for key in [row["slot"], "lut", "grain"]}
            if use_prior:
                influences[previous["slot"]] = fingerprints[previous["slot"]]
            if row["transition"] == "light":
                influences["burn"] = fingerprints["burn"]
            look = template["look"]
            style = template["transitions"]
            key = [
                engine,
                template["canvas"],
                look,
                style,
                row["camera"],
                row["frames"],
                row["transition"],
                row["start"] % look["grain_period_frames"],
                i == 0,
                i == len(clips) - 1,
                influences,
                previous["camera"] if use_prior else None,
                previous["slot"] if use_prior else None,
            ]
            key_hash = hashlib.sha256(json.dumps(key, sort_keys=True, allow_nan=False).encode()).hexdigest()
            p = cache / (key_hash + ".mp4")
            receipt = cache / (key_hash + ".sha256")
            reuse = p.is_file() and receipt.is_file() and receipt.read_text().strip() == digest(p)
            if not reuse:
                make_plate(p, row, previous, files, look, style, w, h, fps, i == len(clips) - 1)
                value = digest(p)
                with tempfile.NamedTemporaryFile(mode="w", dir=cache, delete=False) as f:
                    f.write(value + "\n")
                os.replace(f.name, receipt)
            row.update(plate_sha256=receipt.read_text().strip(), reused=reuse)
            link(p, job / "plates" / f"{i:03}.mp4")
        write_edit(job, target, episode, template, clips, signals, frames, mix)
        save(job / "signals.json", signals)
        save(
            job / "composition.json",
            {
                "template": template["id"],
                "title": episode["title"],
                "frames": frames,
                "assets": fingerprints,
                "shots": clips,
                "look": template["look"],
            },
        )
        if args.render:
            (job / "plates.txt").write_text("".join(f"file 'plates/{i:03}.mp4'\n" for i in range(len(clips))))
            cmd = [
                FFMPEG,
                "-v",
                "error",
                "-nostdin",
                "-f",
                "concat",
                "-safe",
                "1",
                "-i",
                "plates.txt",
            ]
            if "mix" in files:
                cmd += ["-i", str(files["mix"])]
            cmd += [
                "-map",
                "0:v",
                "-vf",
                "ass=titles.ass",
                "-c:v",
                "libx264",
                "-threads",
                "3",
                "-preset",
                "veryfast",
                "-crf",
                "17",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(fps),
            ]
            if "mix" in files:
                cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
            cmd += [
                "-t",
                f"{frames / fps:.9f}",
                "-movflags",
                "+faststart",
                "preview.mp4",
            ]
            run(cmd, cwd=job)
        job.rename(target)
    print(f"{len(clips)} shots, {frames} frames, {sum(r['reused'] for r in clips)} cached plates. {target}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("episode", type=Path)
    parser.add_argument("--template", type=Path, default=Path(__file__).with_name("moon-in-a-bowl.json"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--render", action="store_true", help="Also encode a captioned preview")
    build(parser.parse_args())
