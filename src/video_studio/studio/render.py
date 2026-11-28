"""Render a cut of a project's media with ffmpeg: the segments of an Edl, joined, with the edited words as captions.

Cuts that play the source in order are made in one pass. A cut that jumps back (a reorder) is first assembled segment
by segment into a temporary file: in one pass ffmpeg would have to hold every frame between the jump's two ends.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from video_studio import broll
from video_studio import caption_styles as cs
from video_studio import edit_ops as eo
from video_studio.caption_pipeline import _source_input, broll_inputs, crop_rect
from video_studio.render import RenderError, _ffmpeg, _run_with_progress, _threads
from video_studio.render import _run as run_ffmpeg
from video_studio.studio.sources import Source

MAX_SIDE = 1920
TARGET_9_16 = (1080, 1920)
FADE_S = 0.012
Progress = Callable[[float], None]


@dataclass(frozen=True)
class RenderOptions:
    aspect: str = "source"  # "source" keeps the media's own shape; "9:16" crops to a vertical video
    caption_style: str | None = None  # a caption style id; None draws no captions
    caption_style_spec: cs.CaptionStyleSpec | None = None  # exact approved settings, when supplied
    normalize: bool = True  # bring the loudness to -16 LUFS
    center_x: float = 0.5  # where the 9:16 crop is centred, 0 to 1 across the frame
    broll_slots: tuple[broll.BrollSlot, ...] = ()


def is_in_order(edl: eo.Edl) -> bool:
    return all(a.src_end_ms <= b.src_start_ms for a, b in zip(edl.segments, edl.segments[1:], strict=False))


def output_size(source: Source, options: RenderOptions) -> tuple[int, int]:
    if options.aspect == "9:16":
        return TARGET_9_16
    scale = min(1.0, MAX_SIDE / max(source.width, source.height))
    return max(2, round(source.width * scale / 2) * 2), max(2, round(source.height * scale / 2) * 2)


def filtergraph(
    edl: eo.Edl, source: Source, options: RenderOptions, captions: bool, size: tuple[int, int], fps: int
) -> str:
    """filter_complex for input 0 = the media and, with `captions`, input 1 = the caption PNG track."""
    parts: list[str] = []
    labels: list[str] = []
    for i, s in enumerate(edl.segments):
        a, b = s.src_start_ms / 1000, s.src_end_ms / 1000
        d = b - a
        label = ""
        if source.has_video:
            parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
            label += f"[v{i}]"
        if source.has_audio:
            # A tiny fade at each cut so a join never clicks; apad fills any stretch where the audio ended early.
            parts.append(
                f"[0:a]apad,atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,"
                f"aformat=sample_rates=48000:channel_layouts=stereo,"
                f"afade=t=in:st=0:d={FADE_S},afade=t=out:st={max(0.0, d - FADE_S):.3f}:d={FADE_S}[a{i}]"
            )
            label += f"[a{i}]"
        labels.append(label)
    v, a_ = int(source.has_video), int(source.has_audio)
    outs = ("[vc]" if v else "") + ("[ac]" if a_ else "")
    parts.append(f"{''.join(labels)}concat=n={len(labels)}:v={v}:a={a_}{outs}")
    width, height = size
    if source.has_video:
        chain = f"[vc]fps={fps}"
        if options.aspect == "9:16":
            cw, ch, cx, cy = crop_rect(source.width, source.height, options.center_x)
            chain += f",crop={cw}:{ch}:{cx}:{cy}"
        chain += f",scale={width}:{height}:flags=lanczos,setsar=1"
        parts.append(chain + "[vz]")
        base = "vz"
        if options.broll_slots:
            visual_graph, base = broll.broll_filter_complex(
                options.broll_slots, width, height, base, first_input=2 if captions else 1
            )
            parts.append(visual_graph)
        if captions:
            parts.append("[1:v]format=rgba[cap]")
            parts.append(f"[{base}][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vout]")
        else:
            parts.append(f"[{base}]format=yuv420p[vout]")
    if source.has_audio:
        norm = "loudnorm=I=-16:TP=-1.5:LRA=11," if options.normalize else ""
        parts.append(f"[ac]{norm}aresample=44100[aout]")
    return ";\n".join(parts)


def _assemble(source: Source, edl: eo.Edl, work: Path, timeout: int, progress: Progress) -> tuple[Source, eo.Edl]:
    """Cut each segment into its own file at high quality and join them in play order. Returns the joined media and the
    cut that plays all of it."""
    work.mkdir(parents=True, exist_ok=True)
    pieces: list[Path] = []
    for i, s in enumerate(edl.segments):
        piece = work / f"piece_{i:04d}.mkv"
        cmd = [
            _ffmpeg(), "-hide_banner", "-y", "-protocol_whitelist", "file", "-f", source.container,
            "-ss", f"{s.src_start_ms / 1000:.3f}", "-t", f"{s.duration_ms / 1000:.3f}", "-i", str(source.path),
        ]  # fmt: skip
        if source.has_video:
            cmd += [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "14",
                "-pix_fmt",
                "yuv420p",
                "-r",
                str(round(source.fps)),
            ]
        if source.has_audio:
            cmd += ["-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"]
        run_ffmpeg([*cmd, *_threads(), str(piece)], timeout)
        pieces.append(piece)
        progress((i + 1) / len(edl.segments))
    listing = work / "pieces.txt"
    listing.write_text("".join(f"file '{p.name}'\n" for p in pieces))
    joined = work / "assembled.mkv"
    run_ffmpeg(
        [_ffmpeg(), "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(joined)],
        timeout,
    )
    for p in pieces:
        p.unlink(missing_ok=True)
    total = edl.duration_ms
    whole = eo.Edl(total, (eo.Segment(0, total, 0),), ())
    return Source(
        joined, "matroska", source.has_video, source.has_audio, total, source.width, source.height, source.fps
    ), whole


def render_cut(
    source: Source,
    edl: eo.Edl,
    words: Sequence[eo.Word],
    out_path: Path,
    work: Path,
    options: RenderOptions,
    timeout: int,
    progress: Progress = lambda _f: None,
) -> dict:
    """Render `edl` of `source` to `out_path` (mp4 for video, m4a for audio). `words` are the edited transcript's
    words, timed in the output, and become captions when `options.caption_style` is set. Returns what was made."""
    if not edl.segments:
        raise RenderError("the cut has nothing to play")
    work.mkdir(parents=True, exist_ok=True)
    edl = eo.snap_edl(edl, source.fps) if source.has_video else edl
    total_ms = edl.duration_ms
    size = output_size(source, options) if source.has_video else (0, 0)
    fps = max(1, min(60, round(source.fps)))
    captions = bool(options.caption_style and source.has_video and words)
    base = Source(
        source.path,
        source.container,
        source.has_video,
        source.has_audio,
        source.duration_ms,
        source.width,
        source.height,
        source.fps,
    )
    if not is_in_order(edl):
        base, edl = _assemble(base, edl, work / "assemble", timeout, lambda f: progress(0.4 * f))
    concat = None
    if captions:
        spec = options.caption_style_spec or cs.get_style(options.caption_style)
        pages = cs.group_pages(list(words), spec.words_per_page)
        concat = cs.rasterize(pages, spec, total_ms, work / "captions", size[0], size[1]).concat_file
    kept_broll, broll_args = broll_inputs(options.broll_slots)
    if len(kept_broll) != len(options.broll_slots):
        raise RenderError("a selected B-roll file is no longer valid")
    graph = work / "filters.txt"
    graph.write_text(filtergraph(edl, base, options, captions, size, fps))
    tmp = out_path.with_suffix(".partial" + out_path.suffix)
    cmd = [_ffmpeg(), "-hide_banner", "-y", *_source_input(base.path, base.container, base.duration_ms / 1000)]
    if captions:
        cmd += ["-protocol_whitelist", "file", "-f", "concat", "-i", str(concat)]
    cmd += broll_args
    cmd += ["-/filter_complex", str(graph)]
    if base.has_video:
        cmd += [
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
        ]
    if base.has_audio:
        cmd += ["-map", "[aout]", "-c:a", "aac", "-b:a", "160k", "-ar", "44100"]
    cmd += [*_threads(), "-t", f"{total_ms / 1000:.3f}"]
    if base.has_video:
        cmd += ["-movflags", "+faststart"]
    else:
        cmd += ["-f", "ipod"]
    _run_with_progress([*cmd, str(tmp)], timeout, total_ms / 1000, lambda f: progress(0.4 + 0.6 * f))
    tmp.replace(out_path)
    shutil.rmtree(work, ignore_errors=True)
    return verify(out_path, total_ms, source.has_video, source.has_audio, size)


def verify(
    path: Path, expect_ms: int, video: bool, audio: bool, size: tuple[int, int], tolerance_ms: int = 250
) -> dict:
    """Check the file is what was asked for. Raises RenderError when it is not."""
    from video_studio.render import probe

    info = probe(path)
    streams = info["streams"]
    has_v = any(s["codec_type"] == "video" for s in streams)
    has_a = any(s["codec_type"] == "audio" for s in streams)
    got_ms = round(float(info["format"]["duration"]) * 1000)
    problems = []
    if has_v != video or has_a != audio:
        problems.append(f"streams video={has_v} audio={has_a}, wanted video={video} audio={audio}")
    if abs(got_ms - expect_ms) > tolerance_ms:
        problems.append(f"length {got_ms} ms, wanted {expect_ms} ms")
    if video and has_v:
        v = next(s for s in streams if s["codec_type"] == "video")
        if (v["width"], v["height"]) != size:
            problems.append(f"size {v['width']}x{v['height']}, wanted {size[0]}x{size[1]}")
    if problems:
        raise RenderError("output check failed: " + "; ".join(problems))
    summary = {"duration_ms": got_ms, "size_bytes": path.stat().st_size, "has_video": has_v, "has_audio": has_a}
    if video:
        summary.update(width=size[0], height=size[1])
    return summary
