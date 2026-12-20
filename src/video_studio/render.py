"""Timeline -> MP4. The renderer reads only the timeline and the files it references."""

import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from video_studio.proc import (
    DEFAULT_MAX_STDERR_BYTES,
    OutputLimitExceeded,
    cpu_seconds,
    drain_pipe_bounded,
    kill_process_group,
    run_bounded,
    wrap_cpu_limit,
)
from video_studio.providers.base import ProviderError
from video_studio.text_shaping import select_font_path, shape_text, wrap_text_lines
from video_studio.timeline import Caption, CaptionStyle, Card, CutFx, Timeline, VisualClip

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "DejaVuSans-Bold.ttf"
MAX_ZOOM = 1.15
log = logging.getLogger(__name__)


def cpu_limits(timeout: int):
    """Deprecated compatibility shim kept for external callers; prefer `video_studio.proc.run_bounded`.

    Caps CPU seconds for one ffmpeg process on Linux. Memory is capped by the worker container's cgroup
    (compose mem_limit), not RLIMIT_AS: ffmpeg with many inputs reserves >8 GB of virtual address space
    while its resident use is far lower, so an address-space cap breaks normal renders.
    """
    import sys

    if not sys.platform.startswith("linux"):
        return None
    cpu = cpu_seconds(timeout)

    def apply() -> None:
        import resource

        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))

    return apply


def _threads(*, deterministic: bool = False) -> list[str]:
    from video_studio.config import get_settings

    # FFmpeg chooses filter workers separately from codec threads. On a many-caption
    # graph its automatic choice can exhaust the worker's process limit.
    limit = "1" if deterministic else str(max(1, get_settings().render_threads))
    return ["-threads", limit, "-filter_threads", limit, "-filter_complex_threads", limit]


_X264_DETERMINISTIC = "threads=1:sliced-threads=0:non-deterministic=0"
_BITEXACT_VIDEO = [
    "-fflags",
    "+bitexact",
    "-flags:v",
    "+bitexact",
    "-map_metadata",
    "-1",
    "-sws_flags",
    "accurate_rnd+bitexact",
]
_BITEXACT_AV = [
    "-fflags",
    "+bitexact",
    "-flags:v",
    "+bitexact",
    "-flags:a",
    "+bitexact",
    "-map_metadata",
    "-1",
    "-sws_flags",
    "accurate_rnd+bitexact",
]


class RenderError(RuntimeError):
    pass


class RenderCancelled(RenderError):
    """Raised when a render is stopped by a cancellation signal."""


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _segment_fingerprint(
    tl: Timeline,
    clip: VisualClip,
    asset_sha256: str,
    asset_kind: str,
    frames: int,
    *,
    strict_source: bool,
    deterministic: bool,
) -> str:
    payload = {
        "w": tl.width,
        "h": tl.height,
        "fps": tl.fps,
        "asset_id": clip.asset_id,
        "asset_sha256": asset_sha256,
        "asset_kind": asset_kind,
        "motion": clip.motion,
        "frames": frames,
        "strict_source": strict_source,
        "deterministic": deterministic,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _is_cached_segment_valid(seg: Path, meta_path: Path, expected_fp: str) -> bool:
    if not seg.is_file() or not meta_path.is_file():
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return meta.get("fingerprint") == expected_fp and meta.get("sha256") == _file_sha256(seg)
    except (OSError, ValueError, TypeError):
        return False


def _write_segment_meta(meta_path: Path, fingerprint: str, sha256_hex: str) -> None:
    tmp = meta_path.with_suffix(meta_path.suffix + ".tmp")
    tmp.write_text(json.dumps({"fingerprint": fingerprint, "sha256": sha256_hex}, sort_keys=True), encoding="utf-8")
    os.replace(tmp, meta_path)


def _run(cmd: list[str], timeout: int) -> None:
    try:
        proc = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"ffmpeg {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if proc.returncode != 0:
        raise RenderError(proc.stderr.decode(errors="replace")[-2000:])


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL the ffmpeg process group (it was started in its own session), so no child keeps stdout open."""
    kill_process_group(proc)


def _run_with_progress(
    cmd: list[str],
    timeout: int,
    total_s: float,
    on_fraction: Callable[[float], None],
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    """Run ffmpeg with `-progress pipe:1` and report out_time / total_s as it encodes.

    The deadline is enforced by a watchdog timer, not by the progress loop: that loop only wakes when ffmpeg writes a
    line, so a silent ffmpeg (a stalled filter or a hung input) would block the worker slot on the pipe forever while
    the heartbeat kept the reaper away. The timer kills the process group at the deadline, which closes stdout and
    ends the loop. Stderr is drained in a bounded reader so noisy output cannot exhaust worker memory.
    When `is_cancelled` is provided, a background monitor checks it periodically and kills the process group promptly.
    """
    if is_cancelled is not None and is_cancelled():
        raise RenderCancelled("render cancelled before ffmpeg start")
    launch_cmd = wrap_cpu_limit([cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]], timeout)
    proc = subprocess.Popen(
        launch_cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    timed_out = threading.Event()
    cancelled = threading.Event()
    done = threading.Event()
    err_sink: dict[str, tuple[bytes, bool]] = {}
    err_thread = threading.Thread(
        target=drain_pipe_bounded,
        args=(proc.stderr, DEFAULT_MAX_STDERR_BYTES),
        kwargs={"on_overflow": "raise", "proc": proc, "sink": err_sink, "key": "stderr"},
        daemon=True,
    )

    def kill_at_deadline() -> None:
        if proc.poll() is None:
            timed_out.set()
            _kill_group(proc)

    def watch_cancel() -> None:
        assert is_cancelled is not None
        while not done.wait(0.2):
            try:
                if is_cancelled():
                    cancelled.set()
                    if proc.poll() is None:
                        _kill_group(proc)
                    return
            except Exception:
                return

    watchdog = threading.Timer(timeout, kill_at_deadline)
    watchdog.daemon = True
    cancel_thread = threading.Thread(target=watch_cancel, daemon=True) if is_cancelled is not None else None
    err_thread.start()
    watchdog.start()
    if cancel_thread is not None:
        cancel_thread.start()
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if is_cancelled is not None and is_cancelled():
                cancelled.set()
                _kill_group(proc)
                break
            line = raw_line.decode("utf-8", errors="replace").strip()
            key, _, value = line.partition("=")
            if key == "out_time_us" and value.isdigit() and total_s > 0:
                on_fraction(min(int(value) / 1e6 / total_s, 1.0))
        returncode = proc.wait()
    finally:
        done.set()
        watchdog.cancel()
        if proc.poll() is None:  # an exception in the loop above: never leave ffmpeg running
            _kill_group(proc)
            proc.wait()
        err_thread.join(2.0)
        if cancel_thread is not None:
            cancel_thread.join(1.0)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                with contextlib.suppress(OSError):
                    pipe.close()
    if cancelled.is_set():
        raise RenderCancelled("render cancelled")
    stderr_bytes, stderr_over = err_sink.get("stderr", (b"", False))
    if stderr_over:
        raise RenderError(f"ffmpeg stderr exceeded {DEFAULT_MAX_STDERR_BYTES} byte limit")
    if timed_out.is_set():
        raise RenderError(f"ffmpeg timed out after {timeout}s")
    if returncode != 0:
        raise RenderError(stderr_bytes.decode(errors="replace")[-2000:])


def _ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise RenderError("ffmpeg is not installed")
    return path


def _frame(ms: int, fps: int) -> int:
    return round(ms * fps / 1000)


def _check_visual_coverage(tl: Timeline) -> list[VisualClip]:
    visuals = tl.visuals()
    cursor = 0
    for v in visuals:
        if v.start_ms != cursor:
            raise RenderError(f"visual track has a gap or overlap at {cursor} ms")
        cursor = v.start_ms + v.duration_ms
    if cursor != tl.duration_ms:
        raise RenderError("visual track does not cover the whole timeline")
    return visuals


# Every segment carries the same colour tags. Stock clips can be HDR (bt2020/PQ); a segment tagged differently
# changes the stream parameters mid-way through the concatenated base video, ffmpeg then re-initialises the final
# filter graph and every caption (and effect) after that point is lost. Tags are relabelled, not tone-mapped.
BT709 = "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv"
BT709_OUT = ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv"]


def visual_demuxer(src: Path, kind: str, scene: int) -> str:
    """The demuxer to force for one scene visual, from its magic bytes (never its name or ffmpeg's own probing).

    Stock and AI media (Pexels, Pixabay, fal, Replicate) is third-party controlled: a "video" that is an HLS playlist
    or a concat script would make ffmpeg open other files. Stills must be PNG, JPEG or WebP; videos MP4/MOV or
    Matroska/WebM. Anything else is refused before ffmpeg runs; retrying would fetch the same bytes.
    """
    from video_studio import ingest

    try:
        if kind == "image":
            return ingest.IMAGE_DEMUXERS[ingest.sniff_image(src)]
        return ingest.FAMILY_DEMUXERS[ingest.sniff(src)]
    except (ingest.UploadRejected, OSError) as exc:
        want = "a PNG, JPEG or WebP image" if kind == "image" else "an MP4, MOV, WebM or MKV video"
        raise ProviderError(
            f"scene {scene + 1}: the {kind} file {src.name} is not {want}, so it was not rendered", retryable=False
        ) from exc


def _still_camera_filter(tl: Timeline, clip: VisualClip, frames: int) -> str:
    """Sample each camera frame from the same fitted still at fractional coordinates."""
    w, h = tl.width, tl.height
    fit = f"trim=end_frame=1,scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,crop={w}:{h},setsar=1"
    hold = f"{fit},tpad=stop_mode=clone:stop={frames - 1}"
    if clip.motion == "none":
        return f"{hold},{BT709}"

    start_zoom, end_zoom, start_anchor, end_anchor = {
        "zoom_in": (1, MAX_ZOOM, 0.5, 0.5),
        "zoom_out": (MAX_ZOOM, 1, 0.5, 0.5),
        "push_in": (1, 1.06, 0.5, 0.5),
        "pull_out": (1.06, 1, 0.5, 0.5),
        "pan_left": (1.08, 1.08, 0.75, 0.25),
        "pan_right": (1.08, 1.08, 0.25, 0.75),
        "parallax": (1, 1.06, 0.5, 0.35),
    }[clip.motion]

    def bounds(zoom: float, anchor: float) -> tuple[float, float, float, float]:
        size = 1 / zoom
        left = (1 - size) * anchor
        top = (1 - size) / 2
        return left, top, left + size, top + size

    # FFmpeg perspective numbers the first displayed frame 1. Move the source
    # rectangle between its endpoints with zero velocity at each cut.
    ease = f"(0.5-0.5*cos(PI*(on-1)/{max(1, frames - 1)}))"
    start, end = bounds(start_zoom, start_anchor), bounds(end_zoom, end_anchor)

    def edge(axis: str, a: float, b: float) -> str:
        if a == b:
            return f"{axis}*{a:.12g}"
        return f"{axis}*({a:.12g}+({b - a:.12g})*{ease})"

    left, top, right, bottom = (edge(axis, a, b) for axis, a, b in zip(("W", "H", "W", "H"), start, end, strict=True))
    camera = (
        f"perspective=x0='{left}':y0='{top}':x1='{right}':y1='{top}':"
        f"x2='{left}':y2='{bottom}':x3='{right}':y3='{bottom}':sense=source:eval=frame:interpolation=cubic"
    )
    return f"{hold},{camera},{BT709}"


def _segment_cmd(
    tl: Timeline,
    clip: VisualClip,
    src: Path,
    kind: str,
    frames: int,
    out: Path,
    demuxer: str,
    *,
    strict_source: bool = False,
    deterministic: bool = False,
) -> list[str]:
    w, h, fps = tl.width, tl.height, tl.fps
    local = ["-protocol_whitelist", "file", "-f", demuxer]
    if strict_source and (kind != "video" or demuxer != "mov"):
        raise RenderError("strict footage requires staged MP4/MOV video")
    det_flags = [*_BITEXACT_VIDEO, "-x264-params", _X264_DETERMINISTIC] if deterministic else []
    common_out = [
        *BT709_OUT,
        "-frames:v",
        str(frames),
        "-an",
        *_threads(deterministic=deterministic),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        *det_flags,
        "-r",
        str(fps),
        str(out),
    ]
    if kind == "image":
        vf = _still_camera_filter(tl, clip, frames)
        return [_ffmpeg(), "-hide_banner", "-y", *local, "-framerate", str(fps), "-i", str(src), "-vf", vf, *common_out]
    if not strict_source and clip.motion in {"push_in", "zoom_in"}:
        sw, sh = (int(w * 1.08) // 2) * 2, (int(h * 1.08) // 2) * 2
        vf = (
            f"scale={sw}:{sh}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h}:(iw-{w})/2:(ih-{h})/2,fps={fps},setsar=1,{BT709}"
        )
    elif not strict_source and clip.motion == "pan_left":
        sw, sh = (int(w * 1.08) // 2) * 2, (int(h * 1.08) // 2) * 2
        vf = (
            f"scale={sw}:{sh}:force_original_aspect_ratio=increase,crop={w}:{h}:0:(ih-{h})/2,fps={fps},setsar=1,{BT709}"
        )
    elif not strict_source and clip.motion == "pan_right":
        sw, sh = (int(w * 1.08) // 2) * 2, (int(h * 1.08) // 2) * 2
        vf = (
            f"scale={sw}:{sh}:force_original_aspect_ratio=increase,"
            f"crop={w}:{h}:iw-{w}:(ih-{h})/2,fps={fps},setsar=1,{BT709}"
        )
    else:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={fps},setsar=1,{BT709}"
    if strict_source:
        # Staging already proved the source prefix. Do not loop it to conceal an
        # insufficient resampled segment, including the outgoing transition tail.
        return [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-nostdin",
            "-xerror",
            "-threads",
            "1",
            "-err_detect",
            "explode",
            "-max_pixels",
            str(4096**2),
            *local,
            "-enable_drefs",
            "0",
            "-use_absolute_path",
            "0",
            "-i",
            str(src),
            "-map",
            "0:v:0",
            "-sn",
            "-dn",
            "-vf",
            vf,
            *common_out,
        ]
    return [_ffmpeg(), "-hide_banner", "-y", "-stream_loop", "-1", *local, "-i", str(src), "-vf", vf, *common_out]


def _render_strict_video_segment(
    tl: Timeline, clip: VisualClip, src: Path, kind: str, frames: int, out: Path, demuxer: str, timeout_s: int
) -> None:
    """Reject short segment output before it reaches the concat/xfade stage."""
    from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence

    if type(frames) is not int or not 1 <= frames <= 7200:
        raise RenderError("strict footage frame count outside creative bounds")
    try:
        _run(_segment_cmd(tl, clip, src, kind, frames, out, demuxer, strict_source=True), timeout_s)
        verify_video_cadence(out, frames, tl.fps, timeout_s=timeout_s)
    except FrameClockError as exc:
        raise RenderError("staged footage does not cover the requested segment and transition tail") from exc


def _hex_rgba(value: str) -> tuple[int, int, int, int]:
    v = value.lstrip("#")
    if len(v) not in (6, 8):
        raise RenderError(f"bad colour {value}")
    r, g, b = (int(v[i : i + 2], 16) for i in (0, 2, 4))
    return r, g, b, int(v[6:8], 16) if len(v) == 8 else 255


def _wrap(text: str, font: ImageFont.FreeTypeFont, max_w: int, draw: ImageDraw.ImageDraw) -> list[str]:
    return wrap_text_lines(text, lambda s: draw.textlength(shape_text(s).text, font=font), max_w)


@dataclass(frozen=True)
class CaptionImage:
    path: Path
    x: int
    y: int


def _load_font(path: Path | None, size: int, text: str = "") -> ImageFont.FreeTypeFont:
    resolved = select_font_path(text, preferred=path)
    if resolved != FONT_PATH:
        try:
            return ImageFont.truetype(str(resolved), size)
        except OSError as exc:
            log.warning("caption font %s unusable (%s); using the bundled font", resolved.name, exc)
    return ImageFont.truetype(str(FONT_PATH), size)


def render_caption_png(
    text: str, style: CaptionStyle, width: int, height: int, out: Path, font_path: Path | None = None
) -> CaptionImage:
    # Scale captions proportionally above 1080p so 1440p (2K) and 2160p (4K) renders stay legible while
    # keeping <=1080p renders pixel-identical.
    short_side = min(width, height)
    res_scale = short_side / 1080.0 if short_side > 1080 else 1.0
    eff_font_size = max(16, round(style.font_size * res_scale))
    eff_stroke_width = round(style.stroke_width * res_scale)
    font = _load_font(font_path, eff_font_size, text)
    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    max_w = int(width * style.max_width_ratio)
    raw_lines = _wrap(text, font, max_w, probe)
    shaped_lines = [shape_text(line) for line in raw_lines]
    line_h = int(eff_font_size * 1.22)
    pad = eff_font_size // 3 + eff_stroke_width
    text_w = max(
        int(probe.textlength(s.text, font=font, **({"direction": s.direction} if s.direction else {})))
        for s in shaped_lines
    )
    box_w, box_h = text_w + 2 * pad, line_h * len(shaped_lines) + 2 * pad
    img = Image.new("RGBA", (box_w, box_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if style.box_color:
        draw.rounded_rectangle([0, 0, box_w - 1, box_h - 1], radius=pad, fill=_hex_rgba(style.box_color))
    for i, s in enumerate(shaped_lines):
        dir_kw = {"direction": s.direction} if s.direction else {}
        lw = draw.textlength(s.text, font=font, **dir_kw)
        draw.text(
            ((box_w - lw) / 2, pad + i * line_h),
            s.text,
            font=font,
            fill=_hex_rgba(style.text_color),
            stroke_width=eff_stroke_width,
            stroke_fill=_hex_rgba(style.stroke_color),
            **dir_kw,
        )
    img.save(out, format="PNG")
    x = (width - box_w) // 2
    y = min(max(int(height * style.y_ratio) - box_h // 2, 0), height - box_h)
    return CaptionImage(out, x, y)


DISCLAIMER_STYLE = CaptionStyle(
    font_size=42, text_color="#FFFFFF", stroke_width=2, box_color="#000000C8", max_width_ratio=0.9, y_ratio=0.06
)


# On-screen text (hook, key terms): large, on a solid accent box in the upper third, clear of the captions.
TEXT_CARD_STYLE = CaptionStyle(
    font_size=84, text_color="#FFFFFF", stroke_width=0, box_color="#111111E6", max_width_ratio=0.82, y_ratio=0.2
)


def render_card_png(card: Card, width: int, height: int, out: Path) -> CaptionImage:
    """Disclaimer: a small fixed banner at the top. Text: a bold label in the upper third. Sources: a full-frame
    closing panel."""
    if card.role == "disclaimer":
        return render_caption_png(card.heading, DISCLAIMER_STYLE, width, height, out)
    if card.role == "text":
        return render_caption_png(card.heading, TEXT_CARD_STYLE, width, height, out)
    img = Image.new("RGBA", (width, height), (8, 10, 18, 236))
    draw = ImageDraw.Draw(img)
    heading = ImageFont.truetype(str(FONT_PATH), max(24, width // 13))
    body = ImageFont.truetype(str(FONT_PATH), max(18, width // 24))
    small = ImageFont.truetype(str(FONT_PATH), max(16, width // 30))
    margin = width // 12
    y = height // 6
    draw.text((margin, y), card.heading, font=heading, fill=(255, 255, 255, 255))
    y += int(heading.size * 1.8)
    for line in card.lines:
        for wrapped in _wrap(line, body, width - 2 * margin, draw):
            draw.text((margin, y), wrapped, font=body, fill=(214, 224, 240, 255))
            y += int(body.size * 1.35)
        y += body.size // 3
    if card.footer:
        fy = height - height // 6
        for wrapped in _wrap(card.footer, small, width - 2 * margin, draw):
            draw.text((margin, fy), wrapped, font=small, fill=(255, 214, 102, 255))
            fy += int(small.size * 1.35)
    img.save(out, format="PNG")
    return CaptionImage(out, 0, 0)


def xfade_frames(tl: Timeline, visuals: list[VisualClip]) -> list[int]:
    """Frames of xfade at each boundary (visual i -> i+1); 0 = hard cut. A transition is at most half of each
    neighbouring scene, so two transitions in one scene never overlap, and is dropped below 2 frames."""
    by_at = {c.at_ms: c for c in tl.cuts}
    fps = tl.fps
    lengths = [_frame(v.start_ms + v.duration_ms, fps) - _frame(v.start_ms, fps) for v in visuals]
    out = []
    for i in range(len(visuals) - 1):
        cut = by_at.get(visuals[i + 1].start_ms)
        n = min(_frame(cut.duration_ms, fps), lengths[i] // 2, lengths[i + 1] // 2) if cut else 0
        out.append(n if n >= 2 else 0)
    return out


def visual_segment_plan(tl: Timeline, visuals: list[VisualClip]) -> tuple[list[int], list[int], list[int], list[int]]:
    """Return (scene frames, transitions, held heads, source tails) on the render clock."""
    frames = [_frame(v.start_ms + v.duration_ms, tl.fps) - _frame(v.start_ms, tl.fps) for v in visuals]
    for i, count in enumerate(frames):
        if count < 1:
            raise RenderError(f"visual clip {i} is shorter than one frame")
    d = xfade_frames(tl, visuals)
    return frames, d, [0] + [n // 2 for n in d], [n - n // 2 for n in d] + [0]


def _xfade_filter(name: str) -> str:
    # whaleyxbt/claude-motion's clamped smoothstep, evaluated on FFmpeg's 1-to-0 progress clock.
    # A and B are samples from the outgoing and incoming planes. Both endpoints stay exact.
    incoming = "(1-P)*(1-P)*(1+2*P)"
    if name == "motion-dissolve":
        return f"transition=custom:expr='A+(B-A)*{incoming}'"
    if name == "motion-iris":
        # Adapt the example's expanding iris to the actual canvas diagonal. A narrow feather
        # reveals the incoming picture across the boundary without introducing a blank frame.
        distance = "hypot(2*X-W+1,2*Y-H+1)/hypot(W-1,H-1)"
        weight = f"clip((1.06*{incoming}-({distance}))/0.06,0,1)"
        return f"transition=custom:expr='A+(B-A)*{weight}'"
    return f"transition={name}"


def _xfade_base_cmd(
    tl: Timeline,
    segments: list[Path],
    heads: list[int],
    cuts: list[CutFx | None],
    d: list[int],
    lengths: list[int],
    out: Path,
    *,
    deterministic: bool = False,
) -> list[str]:
    """Join the scene segments with xfade transitions. Segment i holds its scene plus the second half of the next
    transition; `heads[i]` frames of its first picture are held in front for the first half of the previous one.
    Each xfade starts half a transition before the cut, so the result has exactly the timeline's frame count."""
    fps = tl.fps
    inputs: list[str] = []
    filters: list[str] = []
    for i, seg in enumerate(segments):
        inputs += ["-threads", "1", "-i", str(seg)]
        pad = f"tpad=start={heads[i]}:start_mode=clone," if heads[i] else ""
        filters.append(f"[{i}:v]{pad}settb=1/{fps},setpts=N,fps=fps={fps}:eof_action=pass,format=yuv420p[s{i}]")
    cur, length = "s0", lengths[0]
    for i in range(1, len(segments)):
        nxt = f"x{i}"
        n = d[i - 1]
        cut = cuts[i - 1]
        if n and cut is not None:
            filters.append(
                f"[{cur}][s{i}]xfade={_xfade_filter(cut.name)}:duration={n / fps:.6f}:"
                f"offset={(length - n) / fps:.6f},settb=1/{fps},setpts=N,fps=fps={fps}:eof_action=pass[{nxt}]"
            )
            length += lengths[i] - n
        else:
            # concat changes the time base; restore the timeline clock before the next transition.
            filters.append(
                f"[{cur}][s{i}]concat=n=2:v=1:a=0,settb=1/{fps},setpts=N,fps=fps={fps}:eof_action=pass[{nxt}]"
            )
            length += lengths[i]
        cur = nxt
    filters.append(f"[{cur}]{BT709}[base]")
    graph = out.parent / "base_filters.txt"
    graph.write_text(";\n".join(filters))
    det_flags = [*_BITEXACT_VIDEO, "-x264-params", _X264_DETERMINISTIC] if deterministic else []
    return [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        *inputs,
        "-/filter_complex",
        str(graph),
        "-map",
        "[base]",
        *BT709_OUT,
        "-an",
        *_threads(deterministic=deterministic),
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-pix_fmt",
        "yuv420p",
        *det_flags,
        "-r",
        str(fps),
        str(out),
    ]


def caption_words(captions: list[Caption]) -> list:
    """Word timings for every caption: recognised ones when the caption has them, else the cue's time shared by
    character count (the same weighting the cue planner uses)."""
    import re

    from video_studio.edit_ops import Word

    out: list[Word] = []
    for c in captions:
        end = c.start_ms + c.duration_ms
        if c.words:
            out += [Word(w.text, max(c.start_ms, w.start_ms), min(end, max(w.end_ms, w.start_ms + 1))) for w in c.words]
            continue
        tokens = c.text.split()
        weights = [max(1, len(re.sub(r"[^\w]", "", t))) for t in tokens]
        total, acc = sum(weights), 0
        for t, w in zip(tokens, weights, strict=True):
            start = c.start_ms + round(c.duration_ms * acc / total)
            acc += w
            out.append(Word(t, start, max(start + 1, c.start_ms + round(c.duration_ms * acc / total))))
    return out


def render_caption_track(tl: Timeline, work_dir: Path, font_path: Path | None) -> Path:
    """Rasterize the timeline's caption preset into one transparent overlay stream (an ffmpeg concat list)."""
    from video_studio import caption_styles as cs

    assert tl.caption_preset is not None
    spec = cs.get_style(tl.caption_preset.style)
    if tl.caption_preset.emoji is not None:
        spec = spec.model_copy(update={"emoji": tl.caption_preset.emoji})
    pages: list[cs.Page] = []
    # Pages never span two cues, so nothing shows across a <break>; inside a cue a page holds until the next one.
    for c in tl.captions():
        cue = cs.group_pages(caption_words([c]), spec.words_per_page, hold_ms=0)
        for k, page in enumerate(cue):
            end = cue[k + 1].start_ms if k + 1 < len(cue) else c.start_ms + c.duration_ms
            pages.append(cs.Page(page.words, page.start_ms, max(end, page.start_ms + 1)))
    raster = cs.rasterize(pages, spec, tl.duration_ms, work_dir / "captions", tl.width, tl.height, font_path=font_path)
    return raster.concat_file


Progress = Callable[[float, str], None]
SEGMENT_SHARE = 0.45  # share of render time spent on per-scene segments; the rest is the final encode


def render(
    tl: Timeline,
    asset_root: Path,
    work_dir: Path,
    out_path: Path,
    timeout_s: int = 900,
    progress: Progress = lambda _f, _d: None,
    effects_root: Path | None = None,
    *,
    strict_video_assets: frozenset[str] = frozenset(),
    creative_overlay: Path | None = None,
    deterministic: bool = False,
    audio_sample_rate: int = 44100,
    audio_channels: int = 2,
    is_cancelled: Callable[[], bool] | None = None,
) -> Path:
    """Render `tl` to `out_path`. Asset paths in the timeline are relative to `asset_root`; effect asset paths
    (tl.effects) are relative to `effects_root`, and an effect whose file is missing is left out.

    `progress(fraction, detail)` is called with fraction in [0, 1] of this render.
    `strict_video_assets` is an internal, worker-selected set of already staged and prefix-verified video IDs.
    The default preserves legacy stock-video looping; never take this set directly from public input.
    `creative_overlay` is a server-generated full-canvas alpha MOV in the private asset snapshot.
    """
    from video_studio import effects as fxmod

    try:
        tl.require_renderable()
    except ValueError as exc:
        raise RenderError(str(exc)) from None
    work_dir.mkdir(parents=True, exist_ok=True)
    if (strict_video_assets or creative_overlay is not None) and tl.effects is not None and tl.effects.beat_sync:
        raise RenderError("beat snapping is not supported for strict footage or creative overlays")
    fx = fxmod.usable_effects(tl.effects, effects_root, fallback_root=asset_root)
    if tl.effects and len(tl.effects.transitions) != (len(fx.transitions) if fx else 0):
        # Files can disappear between planning and rendering. Replace just the lost picture
        # transitions, preserving explicit native cuts and the rest of the pack.
        existing = {cut.at_ms for cut in tl.cuts}
        missing = [
            CutFx(at_ms=v.start_ms, name="motion-dissolve")
            for v in tl.visuals()[1:]
            if v.start_ms not in existing
            and tl.effects.covers_cut(v.start_ms)
            and not (fx and fx.covers_cut(v.start_ms))
        ]
        tl = tl.model_copy(update={"cuts": [*tl.cuts, *missing]})
    tl = fxmod.beat_snapped_timeline(tl.model_copy(update={"effects": fx}), fx, effects_root, fallback_root=asset_root)
    fx = tl.effects
    visuals = _check_visual_coverage(tl)
    fps = tl.fps
    if strict_video_assets and not strict_video_assets <= {
        v.asset_id for v in visuals if tl.asset(v.asset_id).kind == "video"
    }:
        raise RenderError("strict footage must reference a video in the visual track")

    creative_inputs: list[str] = []
    if creative_overlay is not None:
        from video_studio.graphics.creative_overlay import CreativeOverlayError, prepare_creative_overlay

        try:
            creative_inputs = prepare_creative_overlay(
                creative_overlay,
                asset_root,
                width=tl.width,
                height=tl.height,
                frames=_frame(tl.duration_ms, fps),
                fps=fps,
                timeout_s=timeout_s,
            )
        except CreativeOverlayError as exc:
            raise RenderError("creative overlay does not match the timeline") from exc
        # Decode the entire bounded track before rendering. A packet clock alone
        # cannot prove that its alpha frames are playable.
        _run(
            [_ffmpeg(), "-v", "error", "-nostdin", "-xerror", *creative_inputs, "-map", "0:v:0", "-f", "null", "-"],
            timeout_s,
        )

    # xfade at scene cuts: frames per boundary; a segment is rendered longer by the second half of the next one.
    scene_frames, d, heads, tails = visual_segment_plan(tl, visuals)
    sources = [asset_root / tl.asset(c.asset_id).path for c in visuals]
    kinds = [tl.asset(c.asset_id).kind for c in visuals]
    demuxers = [visual_demuxer(src, kind, i) for i, (src, kind) in enumerate(zip(sources, kinds, strict=True))]
    segments: list[Path] = []
    lengths: list[int] = []
    for i, clip in enumerate(visuals):
        if is_cancelled is not None and is_cancelled():
            raise RenderCancelled(f"cancelled before scene {i + 1}/{len(visuals)}")
        frames = scene_frames[i]
        asset = tl.asset(clip.asset_id)
        seg = work_dir / f"seg_{i:03d}.mp4"
        seg_meta = work_dir / f"seg_{i:03d}.meta.json"
        seg_frames = frames + tails[i]
        is_strict = clip.asset_id in strict_video_assets
        seg_fp = _segment_fingerprint(
            tl,
            clip,
            asset.sha256,
            asset.kind,
            seg_frames,
            strict_source=is_strict,
            deterministic=deterministic,
        )
        progress(SEGMENT_SHARE * i / len(visuals), f"scene {i + 1}/{len(visuals)}")
        if not _is_cached_segment_valid(seg, seg_meta, seg_fp):
            seg_tmp = work_dir / f"seg_{i:03d}.partial.mp4"
            seg_tmp.unlink(missing_ok=True)
            try:
                if is_strict:
                    _render_strict_video_segment(
                        tl, clip, sources[i], asset.kind, seg_frames, seg_tmp, demuxers[i], timeout_s
                    )
                else:
                    _run(
                        _segment_cmd(
                            tl,
                            clip,
                            sources[i],
                            asset.kind,
                            seg_frames,
                            seg_tmp,
                            demuxers[i],
                            deterministic=deterministic,
                        ),
                        timeout_s,
                    )
                if not seg_tmp.is_file():
                    raise RenderError(f"ffmpeg did not produce scene segment {i + 1}/{len(visuals)}: {seg_tmp.name}")
                os.replace(seg_tmp, seg)
            except BaseException:
                seg_tmp.unlink(missing_ok=True)
                raise
            _write_segment_meta(seg_meta, seg_fp, _file_sha256(seg))
        segments.append(seg)
        lengths.append(heads[i] + frames + tails[i])
    if is_cancelled is not None and is_cancelled():
        raise RenderCancelled("cancelled before base assembly")
    progress(SEGMENT_SHARE, "compositing captions and audio")

    base = work_dir / "base.mp4"
    if any(d):
        by_at = {c.at_ms: c for c in tl.cuts}
        cuts = [by_at.get(v.start_ms) for v in visuals[1:]]
        _run(_xfade_base_cmd(tl, segments, heads, cuts, d, lengths, base, deterministic=deterministic), timeout_s)
    else:
        concat_list = work_dir / "segments.txt"
        concat_list.write_text("".join(f"file '{s.name}'\n" for s in segments))
        concat_det = ["-fflags", "+bitexact", "-map_metadata", "-1"] if deterministic else []
        _run(
            [
                _ffmpeg(),
                "-hide_banner",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_list),
                *concat_det,
                "-c",
                "copy",
                str(base),
            ],
            timeout_s,
        )

    # The base video never changes parameters on purpose; never rebuild the graph mid-stream (that drops captions).
    inputs: list[str] = ["-reinit_filter", "0", "-i", str(base)]
    filters: list[str] = []
    audio = tl.audio()
    # Single-threaded decoders for audio and caption stills: each input otherwise spawns one decoder thread
    # per CPU, and ~20 inputs x 2 concurrent jobs exhausts the worker's pids limit (EAGAIN).
    for a in audio:
        inputs += ["-threads", "1", "-protocol_whitelist", "file", "-i", str(asset_root / tl.asset(a.asset_id).path)]
    caption_font = fxmod.font_path(fx, effects_root, fallback_root=asset_root)
    if tl.caption_font is not None:
        custom = asset_root / tl.caption_font.path
        if custom.is_file():
            caption_font = custom
        else:
            log.warning("caption font %s is missing; using the default font", tl.caption_font.id)
    caption_track: Path | None = None
    if tl.caption_preset is not None:
        caption_track = render_caption_track(tl, work_dir, caption_font)
        inputs += ["-threads", "1", "-protocol_whitelist", "file", "-f", "concat", "-i", str(caption_track)]
        caption_imgs = []
    else:
        caption_imgs = [
            render_caption_png(
                c.text, tl.caption_style, tl.width, tl.height, work_dir / f"cap_{i:03d}.png", font_path=caption_font
            )
            for i, c in enumerate(tl.captions())
        ]
    card_imgs = [
        render_card_png(c, tl.width, tl.height, work_dir / f"card_{i:02d}.png") for i, c in enumerate(tl.cards())
    ]
    for ci in caption_imgs + card_imgs:
        inputs += ["-threads", "1", "-i", str(ci.path)]

    v_label = "0:v"
    track_inputs = 1 if caption_track is not None else 0
    first_cap = 1 + len(audio) + track_inputs
    # Creative alpha follows still inputs; effect indices must account for it.
    creative_index = first_cap + len(caption_imgs) + len(card_imgs)
    inputs += creative_inputs
    first_fx = creative_index + int(bool(creative_inputs))
    fx_graph = fxmod.Graph()
    if fx is not None and fxmod.has_video(fx):
        # Grade, transitions and textures go under the captions so the text stays clean and readable.
        v_label = fxmod.video_graph(tl, fx, effects_root, "0:v", first_fx, fx_graph, fallback_root=asset_root)
        filters += fx_graph.filters
        fx_graph.filters = []
    if creative_inputs:
        filters.append(f"[{creative_index}:v]settb=1/{fps},setpts=N,format=yuva444p[creativealpha]")
        filters.append(
            f"[{v_label}][creativealpha]overlay=0:0:eof_action=pass:repeatlast=0:"
            "format=yuv420:alpha=straight[vcreative]"
        )
        v_label = "vcreative"
    if caption_track is not None:
        filters.append(f"[{1 + len(audio)}:v]format=rgba[captrack]")
        filters.append(f"[{v_label}][captrack]overlay=0:0:eof_action=pass:format=auto[vcap]")
        v_label = "vcap"
    # Cards go on top of captions so the disclaimer is never covered; their stills follow the captions' inputs.
    overlays = list(zip(tl.captions(), caption_imgs, strict=True)) if caption_imgs else []
    overlays += list(zip(tl.cards(), card_imgs, strict=True))
    for i, (cue, ci) in enumerate(overlays):
        start, end = cue.start_ms / 1000, (cue.start_ms + cue.duration_ms) / 1000
        nxt = f"v{i}"
        filters.append(
            f"[{v_label}][{first_cap + i}:v]overlay=x={ci.x}:y={ci.y}:"
            f"enable='gte(t,{start:.3f})*lt(t,{end:.3f})'[{nxt}]"
        )
        v_label = nxt

    total_s = tl.duration_ms / 1000
    cl_layout = "mono" if audio_channels == 1 else "stereo"
    a_labels = []
    for i, a in enumerate(audio):
        delay = a.start_ms
        delay_arg = f"{delay}" if audio_channels == 1 else f"{delay}|{delay}"
        filters.append(
            f"[{1 + i}:a]aresample={audio_sample_rate},aformat=channel_layouts={cl_layout},"
            f"atrim=0:{a.duration_ms / 1000:.3f},adelay={delay_arg},volume={a.gain_db}dB[a{i}]"
        )
        a_labels.append(f"[a{i}]")
    if fx is not None and fxmod.has_audio(fx):
        if a_labels:
            mix = f"amix=inputs={len(a_labels)}:normalize=0" if len(a_labels) > 1 else "anull"
            filters.append(f"{''.join(a_labels)}{mix}[speech]")
        else:
            filters.append(f"anullsrc=r={audio_sample_rate}:cl={cl_layout},atrim=0:{total_s:.3f}[speech]")
        # Graph input numbers continue after the video effects' inputs, so the base index is the same.
        mixed = fxmod.audio_graph(tl, fx, effects_root, "speech", first_fx, fx_graph, fallback_root=asset_root)
        filters += fx_graph.filters
        filters.append(f"[{mixed}]apad,atrim=0:{total_s:.3f}[aout]")
    elif a_labels:
        mix = (
            f"{''.join(a_labels)}amix=inputs={len(a_labels)}:normalize=0"
            if len(a_labels) > 1
            else f"{a_labels[0]}anull"
        )
        filters.append(f"{mix},apad,atrim=0:{total_s:.3f}[aout]")
    else:
        filters.append(f"anullsrc=r={audio_sample_rate}:cl={cl_layout},atrim=0:{total_s:.3f}[aout]")
    inputs += fx_graph.inputs

    maps = ["-map", f"[{v_label}]" if v_label != "0:v" else "0:v", "-map", "[aout]"]
    filter_file = work_dir / "filters.txt"
    filter_file.write_text(";\n".join(filters))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_suffix(".partial.mp4")
    tmp_out.unlink(missing_ok=True)
    det_final = [*_BITEXACT_AV, "-x264-params", _X264_DETERMINISTIC] if deterministic else []
    high_resolution = max(tl.width, tl.height) > 1920
    # UHD (1440p/2160p) encodes use veryfast + zerolatency (when non-deterministic) so x264 avoids deep
    # lookahead frame buffers and stays comfortably within the worker container memory limit.
    v_preset = "veryfast" if high_resolution else "medium"
    uhd_tune = ["-tune", "zerolatency"] if (high_resolution and not deterministic) else []
    ai_meta: list[str] = []
    movflags = "+faststart"
    for asset in tl.assets:
        prov = asset.provenance
        if prov.ai_generated is True:
            movflags = "+faststart+use_metadata_tags"
            ai_meta.extend(["-metadata", "ai_generated=true"])
            if prov.voice:
                ai_meta.extend(["-metadata", f"ai_voice_id={prov.voice}"])
            if prov.model_id:
                ai_meta.extend(["-metadata", f"ai_model={prov.model_id}"])
            if prov.license:
                ai_meta.extend(["-metadata", f"ai_license={prov.license}"])
            if prov.watermark_id:
                ai_meta.extend(["-metadata", f"ai_watermark_id={prov.watermark_id}"])
                ai_meta.extend(
                    [
                        "-metadata",
                        f"comment=AI-generated synthetic voice (watermark={prov.watermark_id}, license={prov.license})",
                    ]
                )
            break
    try:
        _run_with_progress(
            [
                _ffmpeg(),
                "-hide_banner",
                "-y",
                *inputs,
                "-/filter_complex",
                str(filter_file),
                *maps,
                *_threads(deterministic=deterministic),
                "-c:v",
                "libx264",
                "-preset",
                v_preset,
                *uhd_tune,
                "-crf",
                "20",
                "-pix_fmt",
                "yuv420p",
                *det_final,
                "-r",
                str(fps),
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-ar",
                str(audio_sample_rate),
                "-ac",
                str(audio_channels),
                "-t",
                f"{total_s:.3f}",
                "-movflags",
                movflags,
                *ai_meta,
                str(tmp_out),
            ],
            timeout_s,
            total_s,
            lambda f: progress(SEGMENT_SHARE + (1 - SEGMENT_SHARE) * f, f"encoding {f:.0%}"),
            is_cancelled=is_cancelled,
        )
        if not tmp_out.is_file():
            raise RenderError(f"ffmpeg did not produce output file: {tmp_out.name}")
        if creative_inputs:
            from video_studio.graphics.video_clock import FrameClockError, verify_video_cadence

            try:
                verify_video_cadence(tmp_out, _frame(tl.duration_ms, fps), fps, timeout_s=timeout_s)
            except FrameClockError as exc:
                raise RenderError("creative composition output frame clock mismatch") from exc
        tmp_out.replace(out_path)
    except BaseException:
        tmp_out.unlink(missing_ok=True)
        raise
    progress(1.0, "encoded")
    return out_path


def probe(path: Path) -> dict:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RenderError("ffprobe is not installed")
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True,
        timeout=60,
        check=True,
    )
    return json.loads(proc.stdout)


def verify_output(path: Path, tl: Timeline, tolerance_ms: int = 150) -> dict:
    """Check the rendered file matches the timeline contract. Returns a summary; raises on mismatch."""
    info = probe(path)
    video = [s for s in info["streams"] if s["codec_type"] == "video"]
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    problems = []
    if len(video) != 1 or len(audio) != 1:
        problems.append(f"expected 1 video + 1 audio stream, got {len(video)} + {len(audio)}")
    else:
        v, a = video[0], audio[0]
        if (v["width"], v["height"]) != (tl.width, tl.height):
            problems.append(f"resolution {v['width']}x{v['height']} != {tl.width}x{tl.height}")
        if v["codec_name"] != "h264" or v.get("pix_fmt") != "yuv420p":
            problems.append(f"video codec {v['codec_name']}/{v.get('pix_fmt')}")
        if a["codec_name"] != "aac":
            problems.append(f"audio codec {a['codec_name']}")
    duration_ms = round(float(info["format"]["duration"]) * 1000)
    if abs(duration_ms - tl.duration_ms) > tolerance_ms:
        problems.append(f"duration {duration_ms} ms != {tl.duration_ms} ms")
    if problems:
        raise RenderError("output verification failed: " + "; ".join(problems))
    return {
        "width": tl.width,
        "height": tl.height,
        "orientation": tl.orientation,
        "aspect_ratio": tl.aspect_ratio,
        "fps": tl.fps,
        "duration_ms": duration_ms,
        "video_codec": "h264",
        "audio_codec": "aac",
        "pix_fmt": "yuv420p",
        "size_bytes": path.stat().st_size,
    }
