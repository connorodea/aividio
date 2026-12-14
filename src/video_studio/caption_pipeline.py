"""Uploaded talking-head video -> tightened, reframed, captioned 1080x1920 short.

Stages (each writes its artifact into the job directory; a re-run skips finished stages):
  upload      probe the source, extract 16 kHz audio, detect silences      -> media.json, silences.json
  transcribe  Whisper word timings, language auto-detected                  -> words.json
  cut         edit decision list: silences, fillers and retakes removed     -> edl.json
  captions    caption pages, hook title, zoom track; caption PNG track      -> captions.json, captions.srt, captions.vtt
              (a translation child job has translation.json and reuses the stages above)
  render      one ffmpeg pass: cut + crop to 9:16 + zoom + captions + audio -> output.mp4, timeline.json
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from video_studio import broll
from video_studio import caption_styles as cs
from video_studio import edit_ops as eo
from video_studio.asset_library import AssetRejected, chain_fetch, clip_container, library_fetch
from video_studio.captions import Cue, to_ass, to_srt, to_vtt
from video_studio.config import Settings
from video_studio.ingest import durations_agree
from video_studio.pipeline import Cancelled, _sha256
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import RenderError, _ffmpeg, _run_with_progress, _threads, verify_output
from video_studio.timeline import Asset, Caption, CaptionWord, Provenance, Timeline, VisualClip
from video_studio.transcript import build_transcript
from video_studio.transcript_cuts import FillerConfig, find_filler_spans

log = logging.getLogger(__name__)
STAGES = ("upload", "transcribe", "cut", "captions", "render")
STAGE_WEIGHTS = {"upload": 0.05, "transcribe": 0.35, "cut": 0.02, "captions": 0.13, "render": 0.45}
WIDTH, HEIGHT, FPS = 1080, 1920, 30
# Output frame per aspect preset; "original" keeps the source frame (rounded down to even sizes).
ASPECTS: dict[str, tuple[int, int] | None] = {
    "9:16": (1080, 1920),
    "4:5": (1080, 1350),
    "1:1": (1080, 1080),
    "16:9": (1920, 1080),
    "original": None,
}
# Whisper drops "um"/"uh" unless its prompt contains them; this prompt keeps them so they can be cut.
FILLER_PROMPT = "Umm, let me think like, hmm... Okay, here's what I'm, like, thinking. Uh, so, er, yeah."
# Speech recognition gets BASE + PER_S x source seconds before the job fails (CPU Whisper runs near real time).
TRANSCRIBE_TIMEOUT_BASE_S, TRANSCRIBE_TIMEOUT_PER_S = 60, 3.0
MODEL_LOAD_TIMEOUT_S = 900  # the first job on an empty model cache downloads the weights


class ManualBroll(BaseModel):
    """One B-roll cutaway placed by hand; times are on the edited (output) timeline."""

    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    query: str = Field(min_length=1, max_length=80, description="what to search the asset library and stock for")
    layout: str | None = Field(default=None, description="defaults to broll_layout")
    asset_upload_id: str | None = Field(
        default=None, description="optional tenant-owned ready video upload UUID to use directly for this insert"
    )

    @model_validator(mode="after")
    def _window(self) -> ManualBroll:
        if self.layout is not None:
            self.layout = broll.normalize_layout(self.layout)
        broll.manual_slots([self.model_dump()], total_ms=self.end_ms)  # one slot: checks query, layout, length
        return self


class CaptionOptions(BaseModel):
    """Per-job choices for an uploaded video. Every field is optional."""

    style: str = cs.DEFAULT_STYLE
    niche: str | None = Field(default=None, max_length=200, description="channel/topic niche used when style='auto'")
    remove_silences: bool = True
    silence_threshold_ms: int = Field(default=400, ge=200, le=3000, description="pauses at least this long are cut")
    silence_pace: Literal["natural", "fast", "extra_fast"] | None = Field(
        default=None, description="pause pace preset; overrides silence_threshold_ms"
    )
    remove_fillers: bool = True
    filler_words: list[str] = Field(
        default_factory=list,
        max_length=100,
        description="extra single-word or multi-word filler phrases to remove for this video",
    )
    replace_default_fillers: bool = Field(
        default=False,
        description="when true, remove only filler_words instead of the language's built-in fillers",
    )
    filler_language: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z]{2,3}(?:[-_][a-zA-Z0-9]{2,8})?$",
        description="language tag for built-in filler list; defaults to detected or requested language",
    )
    max_phrase_gap_ms: int = Field(
        default=300,
        ge=0,
        le=2000,
        description="max inter-word gap in ms for multi-word filler phrases",
    )
    remove_bad_takes: bool | None = Field(
        default=None, description="cut abandoned takes and keep the last; None follows remove_fillers"
    )
    zoom: bool = True
    zoom_style: Literal["smooth", "linear", "expo", "crash", "pulse", "drift"] = "smooth"
    hook_title: bool = True
    hook_text: str | None = Field(default=None, max_length=80)
    hook_template: str = Field(default="card", description="card, banner, bold or slide")
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$", description="ISO 639-1 code; None detects")
    broll_frequency: int = Field(
        default=0, ge=0, le=100, description="percent of the video covered by transcript-matched stock B-roll; 0 is off"
    )
    aspect: str = Field(default="9:16", description="output frame: 9:16, 4:5, 1:1, 16:9 or original")
    broll_layout: str = Field(
        default="full",
        description="full (cover), rounded, split-50 (split, split_50_50), split-35, pip-tr or pip-br (pip)",
    )
    broll_layout_cycle: list[str] | None = Field(
        default=None,
        max_length=20,
        description="optional per-insert layout cycle for automatic B-roll (e.g. ['cover', 'split_50_50', 'pip'])",
    )
    broll_manual: list[ManualBroll] = Field(
        default_factory=list, max_length=50, description="cutaways placed by hand; they win over automatic ones"
    )
    emojis: bool | None = Field(
        default=None,
        description="override caption-style keyword icons (False disables icons on styles such as fire/emoji)",
    )
    max_emojis: int | None = Field(
        default=None,
        ge=0,
        le=100,
        description="cap total keyword icons drawn by the caption pass",
    )

    @field_validator("aspect")
    @classmethod
    def _known_aspect(cls, v: str) -> str:
        if v not in ASPECTS:
            raise ValueError(f"unknown aspect; choose one of {', '.join(ASPECTS)}")
        return v

    @field_validator("broll_layout")
    @classmethod
    def _known_layout(cls, v: str) -> str:
        return broll.normalize_layout(v)

    @field_validator("broll_layout_cycle")
    @classmethod
    def _known_layout_cycle(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("broll_layout_cycle must contain at least one layout when provided")
        return [broll.normalize_layout(item) for item in v]

    @field_validator("style")
    @classmethod
    def _known_style(cls, v: str) -> str:
        if not cs.is_known_style(v):
            raise ValueError(f"unknown caption style; choose one of {', '.join(cs.STYLES)}")
        return v

    @field_validator("hook_template")
    @classmethod
    def _known_hook_template(cls, v: str) -> str:
        if v not in cs.HOOK_TEMPLATES:
            raise ValueError(f"unknown hook template; choose one of {', '.join(cs.HOOK_TEMPLATES)}")
        return v

    @field_validator("filler_words")
    @classmethod
    def _clean_filler_words(cls, v: list[str]) -> list[str]:
        cleaned: list[str] = []
        for entry in v:
            item = " ".join(str(entry).split())
            if not item:
                raise ValueError("filler_words entries must not be blank")
            if len(item) > 80:
                raise ValueError("filler_words entries must be at most 80 characters")
            cleaned.append(item)
        return cleaned

    @field_validator("hook_text")
    @classmethod
    def _clean_hook(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = " ".join(v.split())
        return v or None


def _write_json(path: Path, data: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    tmp.replace(path)


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    try:
        proc = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout}s") from exc
    except OutputLimitExceeded as exc:
        raise RenderError(f"ffmpeg {exc.stream} exceeded {exc.limit_bytes} byte limit") from exc
    if proc.returncode != 0:
        raise RenderError(proc.stderr.decode(errors="replace")[-2000:])
    return proc


def _source_input(source: Path, container: str, limit_s: float) -> list[str]:
    """Input options for the untrusted source: local file only, demuxer forced to what the upload check found,
    and reading stops at `limit_s`. The container's duration field is attacker-controlled (a patched MKV header
    can claim 30 s for 200 s of streams), so the probed length is enforced on every read, not trusted."""
    return ["-protocol_whitelist", "file", "-f", container, "-t", f"{max(limit_s, 0.001):.3f}", "-i", str(source)]


def _wav_ms(path: Path) -> int:
    import wave

    with wave.open(str(path)) as w:
        return round(w.getnframes() * 1000 / w.getframerate())


def video_ms(source: Path, container: str, timeout: int, limit_ms: int) -> int:
    """How long the source's video track really lasts (read to the end, packets copied, nothing decoded)."""
    proc = _run(
        [_ffmpeg(), "-hide_banner", "-nostats", *_source_input(source, container, limit_ms / 1000),
         "-map", "0:v:0", "-c", "copy", "-f", "null", "-", "-progress", "pipe:1"],
        timeout,
    )  # fmt: skip
    times = re.findall(rb"^out_time_us=(\d+)", proc.stdout, re.MULTILINE)
    return round(int(times[-1]) / 1000) if times else 0


def _pad_wav(path: Path, total_ms: int) -> None:
    """Append silence to a WAV so it lasts `total_ms`."""
    import wave

    with wave.open(str(path)) as w:
        params, frames = w.getparams(), w.readframes(w.getnframes())
    missing = round(total_ms * params.framerate / 1000) - params.nframes
    tmp = path.with_suffix(".pad.wav")
    with wave.open(str(tmp), "wb") as w:
        w.setparams(params)
        w.writeframes(frames + b"\0" * (max(missing, 0) * params.sampwidth * params.nchannels))
    tmp.replace(path)


def extract_audio(source: Path, container: str, out_wav: Path, timeout: int, duration_ms: int) -> Path:
    """Extract a 16 kHz mono WAV on the source timeline, including silence before a late audio track.

    Pad an early audio end with silence when the video verifies the container's reported duration.
    """
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [_ffmpeg(), "-hide_banner", "-y", *_source_input(source, container, duration_ms / 1000), "-vn", "-ac", "1",
         "-af", "aresample=16000:async=1:first_pts=0", "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav)],
        timeout,
    )  # fmt: skip
    try:
        got = _wav_ms(out_wav)
    except (OSError, EOFError, ValueError) as exc:
        raise RenderError("the video's audio could not be read") from exc
    if durations_agree(got, duration_ms):
        return out_wav
    seen = video_ms(source, container, timeout, duration_ms)
    if not durations_agree(seen, duration_ms):
        out_wav.unlink(missing_ok=True)
        raise RenderError(
            f"the file says it is {duration_ms / 1000:.1f} s long but its video track lasts {seen / 1000:.1f} s "
            f"and its audio {got / 1000:.1f} s; the file may be damaged or mislabelled, so re-export it and upload "
            "it again"
        )
    log.info("audio ends at %d ms of %d ms; padding the rest with silence", got, duration_ms)
    _pad_wav(out_wav, duration_ms)
    return out_wav


def transcribe_timeout_s(duration_ms: int) -> float:
    return TRANSCRIBE_TIMEOUT_BASE_S + TRANSCRIBE_TIMEOUT_PER_S * duration_ms / 1000


def _run_limited(work, limit_s: float, overrun_message: str, *, checkpoint: Callable[[], None] | None = None):
    """Run `work` in a helper thread and give up after `limit_s`. A TimeoutError from `work` counts as an overrun."""
    import threading

    box: dict = {}

    def run() -> None:
        try:
            box["result"] = work()
        except BaseException as exc:  # re-raised in the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=run, name="transcribe", daemon=True)
    thread.start()
    if checkpoint is None:
        thread.join(limit_s)
    else:
        deadline = time.monotonic() + limit_s
        while thread.is_alive() and (remaining := deadline - time.monotonic()) > 0:
            checkpoint()
            thread.join(min(remaining, 1.0))
    if thread.is_alive() or isinstance(box.get("error"), TimeoutError):
        raise RenderError(overrun_message)
    if "error" in box:
        raise box["error"]
    return box["result"]


def _transcribe_with_timeout(transcriber, wav: Path, language: str | None, keep: bool, limit_s: float):
    """Give up on speech recognition after `limit_s`. The Whisper path also stops itself at the same deadline
    (between segments), so an abandoned thread does not keep burning CPU for long."""
    return _run_limited(
        lambda: transcriber(wav, language, keep),
        limit_s,
        f"speech recognition took longer than {limit_s:.0f} s; try a shorter video",
    )


def detect_silences(wav: Path, duration_ms: int, timeout: int, noise_db: int = -35, min_s: float = 0.2) -> list:
    proc = _run(
        [_ffmpeg(), "-hide_banner", "-nostats", "-protocol_whitelist", "file", "-i", str(wav), "-af",
         f"silencedetect=noise={noise_db}dB:d={min_s}", "-f", "null", "-"],
        timeout,
    )  # fmt: skip
    return eo.parse_silencedetect(proc.stderr.decode(errors="replace"), duration_ms)


# ---------- subject-aware framing ----------


def skin_center_x(img) -> tuple[float, float] | None:
    """Horizontal centre (0..1) of skin-toned pixels in the upper 75% of a frame, and their share of that area.

    A cheap stand-in for face detection on talking-head footage: classic YCbCr skin ranges, no model, no
    dependency. Returns None when there is too little skin to trust.
    """
    small = img.convert("RGB").resize((96, max(2, round(96 * img.height / img.width))))
    ycc = small.convert("YCbCr")
    w, h = ycc.size
    rows = max(1, int(h * 0.75))
    cols = [0] * w
    total = 0
    px = ycc.load()
    for y in range(rows):
        for x in range(w):
            luma, cb, cr = px[x, y]
            if luma > 60 and 77 <= cb <= 127 and 135 <= cr <= 173:
                cols[x] += 1
                total += 1
    share = total / (w * rows)
    if share < 0.01:
        return None
    centre = sum((x + 0.5) * n for x, n in enumerate(cols)) / total / w
    return centre, share


def subject_center(source: Path, container: str, duration_ms: int, timeout: int, samples: int = 5) -> float:
    """Median skin centre over a few frames; 0.5 (centre crop) when nothing reliable is found."""
    import io
    import statistics

    from PIL import Image

    found: list[float] = []
    for k in range(samples):
        t = duration_ms * (k + 1) / (samples + 1) / 1000
        try:
            proc = _run(
                [_ffmpeg(), "-hide_banner", "-ss", f"{t:.2f}",
                 *_source_input(source, container, duration_ms / 1000 - t),
                 "-frames:v", "1", "-vf", "scale=192:-2", "-f", "image2pipe", "-c:v", "png", "-"],
                timeout,
            )  # fmt: skip
            hit = skin_center_x(Image.open(io.BytesIO(proc.stdout)))
        except (RenderError, OSError, ValueError):
            hit = None
        if hit:
            found.append(hit[0])
    return statistics.median(found) if len(found) * 2 >= samples else 0.5


def output_size(aspect: str, width: int, height: int) -> tuple[int, int]:
    """Output frame (w, h) for an aspect preset; "original" is the source size rounded down to even."""
    fixed = ASPECTS[aspect]
    return fixed if fixed else (width - width % 2, height - height % 2)


def crop_rect(width: int, height: int, center_x: float = 0.5, aspect: str = "9:16") -> tuple[int, int, int, int]:
    """The largest window of the aspect's shape in a width x height frame: (w, h, x, y), even sizes.

    Wide sources slide the window sideways to `center_x`; tall sources slide it down to 40% of the spare height.
    """
    if aspect == "original":
        return width - width % 2, height - height % 2, 0, 0
    out_w, out_h = ASPECTS[aspect]
    if width * out_h >= height * out_w:
        h = height - height % 2
        w = min(width, round(h * out_w / out_h))
        w -= w % 2
        x = round(center_x * width - w / 2)
        x = max(0, min(width - w, x))
        return w, h, x, 0
    w = width - width % 2
    h = min(height, round(w * out_h / out_w))
    h -= h % 2
    y = max(0, min(height - h, round((height - h) * 0.4)))
    return w, h, 0, y


# ---------- hook title ----------


def first_sentence(text: str, max_words: int = 8) -> str:
    """The opening sentence of the transcript, cut to `max_words` and stripped of trailing punctuation."""
    match = re.search(r"^(.+?[.?!])(\s|$)", text.strip())
    sentence = match.group(1) if match else text.strip()
    words = sentence.split()
    if len(words) > max_words:
        words = words[:max_words]
        return " ".join(words).rstrip(",;:") + "…"
    return " ".join(words).rstrip(",;:.")


def hook_text(transcript: str, settings: Settings, provider=None) -> str:
    """A short opening title: from the script provider when one is configured, otherwise the first sentence."""
    if provider is None and settings.script_provider == "openrouter" and settings.openrouter_api_key:
        from video_studio.providers.openrouter_script import OpenRouterScriptProvider

        provider = OpenRouterScriptProvider(settings.openrouter_api_key, settings.openrouter_model)
    if provider is not None:
        try:
            title = provider.generate(f"A catchy hook title for this talking-head clip: {transcript[:400]}").title
            title = " ".join(title.split()).strip("\"'")
            if 2 <= len(title) <= 80:
                return title
        except Exception:  # a hook is a nice-to-have; never fail the job over it
            log.warning("hook title provider failed; using the first sentence", exc_info=True)
    return first_sentence(transcript)


# ---------- render ----------


def build_filtergraph(
    edl: eo.Edl,
    crop: tuple[int, int, int, int],
    zoom_expr: str | None,
    width: int = WIDTH,
    height: int = HEIGHT,
    fps: int = FPS,
    broll_slots: Sequence[broll.BrollSlot] = (),
) -> str:
    """filter_complex for input 0 = source, input 1 = caption PNG track, inputs 2.. = one B-roll clip per slot.
    Outputs [vout] and [aout]. B-roll sits under the captions and never touches the audio."""
    parts: list[str] = []
    labels: list[str] = []
    fade = 0.012
    for i, s in enumerate(edl.segments):
        a, b = s.src_start_ms / 1000, s.src_end_ms / 1000
        d = b - a
        parts.append(f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}]")
        # Tiny fades at every cut so joins never click; apad fills any part where the audio ended before the video.
        parts.append(
            f"[0:a]apad,atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"afade=t=in:st=0:d={fade},afade=t=out:st={max(0.0, d - fade):.3f}:d={fade}[a{i}]"
        )
        labels.append(f"[v{i}][a{i}]")
    parts.append(f"{''.join(labels)}concat=n={len(labels)}:v=1:a=1[vc][ac]")
    cw, ch, cx, cy = crop
    chain = f"[vc]fps={fps},crop={cw}:{ch}:{cx}:{cy},scale={width}:{height}:flags=lanczos,setsar=1"
    if zoom_expr and zoom_expr != "1":
        # y biased up: on a talking head the face sits in the upper half, so punch-ins move towards it.
        chain += f",zoompan=z='{zoom_expr}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)*0.4':d=1:s={width}x{height}:fps={fps}"
    parts.append(chain + "[vz]")
    base = "vz"
    if broll_slots:
        graph, base = broll.broll_filter_complex(broll_slots, width, height, "vz", first_input=2)
        parts.append(graph)
    parts.append("[1:v]format=rgba[cap]")
    parts.append(f"[{base}][cap]overlay=0:0:eof_action=pass:format=auto,format=yuv420p[vout]")
    parts.append("[ac]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]")
    return ";\n".join(parts)


def broll_inputs(slots: Sequence[broll.BrollSlot]) -> tuple[list[broll.BrollSlot], list[str]]:
    """ffmpeg input options for the B-roll clips: each one local-file-only with its demuxer forced (sniffed from its
    magic bytes; a library clip's stored container must agree). A clip that is not MP4/MOV or Matroska/WebM is
    dropped, like a clip that could not be found, so ffmpeg never reads it. Returns the kept slots and their
    arguments, in input order."""
    kept: list[broll.BrollSlot] = []
    args: list[str] = []
    for slot in slots:
        try:
            container = clip_container(Path(str(slot.path)))
        except AssetRejected:
            log.warning("dropping b-roll clip %s: not a video ffmpeg may read", slot.path)
            continue
        kept.append(slot)
        args += ["-protocol_whitelist", "file", "-f", container, "-i", str(slot.path)]
    return kept, args


def render_upload(
    source: Path,
    container: str,
    edl: eo.Edl,
    crop: tuple[int, int, int, int],
    zoom_expr: str | None,
    captions_concat: Path,
    work_dir: Path,
    out_path: Path,
    timeout_s: int,
    source_duration_ms: int,
    progress: Callable[[float], None] = lambda _f: None,
    broll_slots: Sequence[broll.BrollSlot] = (),
    size: tuple[int, int] = (WIDTH, HEIGHT),
) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    broll_slots, broll_args = broll_inputs(broll_slots)
    graph = work_dir / "upload_filters.txt"
    graph.write_text(build_filtergraph(edl, crop, zoom_expr, *size, broll_slots=broll_slots))
    total_s = edl.duration_ms / 1000
    tmp = out_path.with_suffix(".partial.mp4")
    cmd = [
        _ffmpeg(), "-hide_banner", "-y",
        *_source_input(source, container, source_duration_ms / 1000),
        "-protocol_whitelist", "file", "-f", "concat", "-i", str(captions_concat),
        *broll_args,
        "-/filter_complex", str(graph),
        "-map", "[vout]", "-map", "[aout]",
        *_threads(),
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-r", str(FPS),
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
        "-t", f"{total_s:.3f}", "-movflags", "+faststart", str(tmp),
    ]  # fmt: skip
    _run_with_progress(cmd, timeout_s, total_s, progress)
    tmp.replace(out_path)
    return out_path


def output_timeline(
    edl: eo.Edl,
    pages: list[cs.Page],
    spec: cs.CaptionStyleSpec,
    source_sha: str,
    out_name: str = "output.mp4",
    size: tuple[int, int] = (WIDTH, HEIGHT),
    broll_slots: Sequence[broll.BrollSlot] = (),
    broll_credits: Sequence[dict] = (),
    source_provenance: Provenance | None = None,
) -> Timeline:
    """A canonical timeline describing the finished video (base visual, B-roll provenance assets, captions)."""
    total = edl.duration_ms
    assets: list[Asset] = [
        Asset(
            id="source",
            kind="video",
            path=out_name,
            sha256=source_sha,
            provenance=source_provenance or Provenance(source="upload", license="customer-owned"),
        )
    ]
    items: list = [VisualClip(asset_id="source", start_ms=0, duration_ms=total, motion="none")]
    for idx, slot in enumerate(broll_slots):
        if not slot.path:
            continue
        start = max(0, min(slot.start_ms, total - 1))
        end = max(start + 1, min(slot.end_ms, total))
        credit = broll_credits[idx] if idx < len(broll_credits) else {}
        clip_path = Path(slot.path)
        sha = _sha256(clip_path) if clip_path.is_file() else source_sha
        asset_id = f"broll_{idx:02d}"
        assets.append(
            Asset(
                id=asset_id,
                kind="video",
                path=str(slot.path),
                sha256=sha,
                provenance=Provenance(
                    source=str(credit.get("source") or "broll"),
                    license=str(credit.get("license") or "user-supplied"),
                    author=credit.get("author"),
                    url=credit.get("url"),
                    upload_id=credit.get("upload_id"),
                ),
            )
        )
        items.append(VisualClip(asset_id=asset_id, start_ms=start, duration_ms=end - start, motion="none"))
    for p in pages:
        start = min(p.start_ms, total - 1)
        end = min(max(p.end_ms, start + 1), total)
        text = p.text.strip()[:200]
        if text:
            cap_words = [
                CaptionWord(
                    text=w.text[:100],
                    start_ms=max(start, min(end - 1, w.start_ms)),
                    end_ms=max(max(start, min(end - 1, w.start_ms)) + 1, min(end, w.end_ms)),
                )
                for w in p.words
                if w.text.strip()
            ]
            items.append(
                Caption(
                    text=text,
                    start_ms=start,
                    duration_ms=end - start,
                    words=cap_words or None,
                )
            )
    return Timeline(
        width=size[0],
        height=size[1],
        fps=FPS,
        duration_ms=total,
        assets=assets,
        items=items,
        caption_style=spec.caption_style,
        before_duration_ms=edl.source_duration_ms,
        after_duration_ms=edl.duration_ms,
        removed_duration_ms=edl.removed_ms,
        cut_list=edl.to_json(),
    )


# ---------- translated captions ----------


def translated_pages(pages: list[cs.Page], lines: list[str], *, language: str | None = None) -> list[cs.Page]:
    """The same pages at the same times with `lines` as their words. The speech is in another language, so no word
    has a measured time: each page's spoken time is shared out by word/token length (CJK-aware)."""
    from video_studio.text_shaping import tokenize_caption_words

    if len(pages) != len(lines):
        raise RenderError(f"the translation has {len(lines)} lines for {len(pages)} captions")
    out: list[cs.Page] = []
    for page, line in zip(pages, lines, strict=True):
        tokens = tokenize_caption_words(line, language=language) or [line]
        start, spoken = page.start_ms, max(page.words[-1].end_ms - page.start_ms, 1)
        if spoken < len(tokens):  # too short to give each word a moment: the line appears as one piece
            tokens = [line]
        total = max(1, sum(len(t) for t in tokens))
        words, used = [], 0
        for token in tokens:
            first = start + spoken * used // total
            used += len(token)
            words.append(eo.Word(token, first, max(start + spoken * used // total, first + 1)))
        out.append(cs.Page(tuple(words), page.start_ms, page.end_ms))
    return out


# ---------- the pipeline ----------

Transcriber = Callable[[Path, str | None, bool], tuple[list[eo.Word], str | None]]
_ALIGNERS: dict[str, object] = {}


def _speech_aligner(settings: Settings):
    from importlib.util import find_spec

    from video_studio.align import WhisperAligner

    if find_spec("faster_whisper") is None:
        raise RenderError("speech recognition is not installed on this server (install the asr extra)")
    model = settings.upload_whisper_model
    return _ALIGNERS.setdefault(model, WhisperAligner(model_size=model))


def load_speech_model(settings: Settings) -> None:
    """Load Whisper with its own limit, so a download never spends the deadline that scales with the video.

    An abandoned load keeps running, and the next job waits for it instead of starting the download again."""
    aligner = _speech_aligner(settings)

    def work() -> None:
        try:
            aligner.load()
        except Exception as exc:
            log.warning("speech model %s failed to load", settings.upload_whisper_model, exc_info=True)
            raise RenderError("the speech model could not be loaded; try again in a few minutes") from exc

    _run_limited(work, MODEL_LOAD_TIMEOUT_S, "the speech model is still downloading; try again in a few minutes")


def whisper_transcriber(settings: Settings, deadline: float | None = None) -> Transcriber:
    aligner = _speech_aligner(settings)
    model = settings.upload_whisper_model

    def transcribe(wav: Path, language: str | None, keep_fillers: bool) -> tuple[list[eo.Word], str | None]:
        if model.endswith(".en"):
            language = "en"
        prompt = FILLER_PROMPT if keep_fillers and language in (None, "en") else None
        words = aligner.words(wav, language=language, initial_prompt=prompt, deadline=deadline)
        return [eo.Word(w.text, w.start_ms, w.end_ms) for w in words], aligner.language

    return transcribe


def run_caption_pipeline(
    source: Path,
    container: str,
    source_sha: str,
    job_dir: Path,
    settings: Settings,
    options: CaptionOptions,
    transcriber: Transcriber | None = None,
    on_stage: Callable[[str], None] = lambda _s: None,
    is_cancelled: Callable[[], bool] = lambda: False,
    on_progress: Callable[[float, str], None] = lambda _f, _d: None,
    hook_provider=None,
    max_output_ms: int | None = None,
    broll_fetch: broll.Fetch | None = None,
    asset_dir: Path | None = None,
    source_provenance: Provenance | None = None,
    provenance_record: dict | None = None,
) -> dict:
    """Caption `source` into job_dir/output.mp4. `max_output_ms` caps the finished video's length (the plan's
    max_video_seconds for API jobs): whatever is left after the cuts is trimmed from the end."""
    job_dir.mkdir(parents=True, exist_ok=True)
    work = job_dir / "work"
    timeout = settings.render_timeout_s
    done_before = {s: sum(STAGE_WEIGHTS[x] for x in STAGES[: STAGES.index(s)]) for s in STAGES}
    spec = cs.get_style(options.style, niche=options.niche)
    spec_updates: dict[str, object] = {}
    if options.emojis is not None:
        spec_updates["emoji"] = bool(options.emojis)
    if options.max_emojis is not None:
        spec_updates["max_emojis"] = int(options.max_emojis)
    if spec_updates:
        spec = spec.model_copy(update=spec_updates)

    def report(stage: str, fraction: float, detail: str) -> None:
        on_progress(round(done_before[stage] + STAGE_WEIGHTS[stage] * fraction, 4), f"{stage}: {detail}")

    def checkpoint(stage: str) -> None:
        if is_cancelled():
            raise Cancelled(stage)
        on_stage(stage)
        report(stage, 0.0, "started")

    checkpoint("upload")
    media_path, silences_path, wav = job_dir / "media.json", job_dir / "silences.json", work / "audio.wav"
    if not media_path.exists():
        from video_studio.ingest import FAMILY_DEMUXERS, UploadRejected, ffprobe, sniff, validate_probe

        try:
            family = sniff(source)
            media = validate_probe(ffprobe(source, demuxer=FAMILY_DEMUXERS[family]), 24 * 3600, family)
        except UploadRejected as exc:
            raise RenderError(f"source video unreadable: {exc}") from exc
        report("upload", 0.3, "reading the video")
        extract_audio(source, container, wav, timeout, media.duration_ms)
        report("upload", 0.7, "finding pauses")
        silences = detect_silences(wav, media.duration_ms, timeout, min_s=eo.detect_min_s(options.silence_pace))
        center = subject_center(source, container, media.duration_ms, timeout)
        _write_json(silences_path, silences)
        _write_json(media_path, {**media.to_json(), "subject_center_x": center})
    media = json.loads(media_path.read_text())
    out_size = output_size(options.aspect, media["width"], media["height"])
    silences = [tuple(s) for s in json.loads(silences_path.read_text())]

    checkpoint("transcribe")
    words_path = job_dir / "words.json"
    if not words_path.exists():
        if not wav.exists():
            extract_audio(source, container, wav, timeout, media["duration_ms"])
        if transcriber is None:
            report("transcribe", 0.02, "loading the speech model")
            load_speech_model(settings)
        report("transcribe", 0.05, "listening")
        limit = transcribe_timeout_s(media["duration_ms"])
        fn = transcriber or whisper_transcriber(settings, deadline=time.monotonic() + limit)
        words, language = _transcribe_with_timeout(fn, wav, options.language, options.remove_fillers, limit)
        _write_json(words_path, {"language": language, "words": [asdict(w) for w in words]})
    raw = json.loads(words_path.read_text())
    words = [eo.Word(**w) for w in raw["words"]]
    language = raw.get("language")

    speakers_path = job_dir / "speakers.json"
    if not speakers_path.exists() and wav.exists():
        try:
            from video_studio.diarize import label_wav

            labels = label_wav(wav, words)
            _write_json(speakers_path, {"speakers": max(labels, default=-1) + 1, "labels": labels})
        except Exception:
            log.warning("speaker labels failed; the video is captioned without them", exc_info=True)

    checkpoint("cut")
    filler_cfg = FillerConfig(
        language=options.filler_language or language or options.language or "en",
        extra_fillers=tuple(options.filler_words),
        replace_defaults=options.replace_default_fillers,
        max_phrase_gap_ms=options.max_phrase_gap_ms,
    )
    filler_spans = find_filler_spans(words, filler_cfg) if options.remove_fillers else []
    filler_indices = {idx for a_i, b_i in filler_spans for idx in range(a_i, b_i)}
    edl_path = job_dir / "edl.json"
    if not edl_path.exists():
        flags = {
            "remove_silences": options.remove_silences,
            "remove_fillers": options.remove_fillers,
            "remove_retakes": options.remove_fillers if options.remove_bad_takes is None else options.remove_bad_takes,
        }
        if options.silence_pace:
            cut = eo.pace_options(options.silence_pace, **flags)
        else:
            cut = eo.CutOptions(min_silence_ms=options.silence_threshold_ms, **flags)
        edl = eo.build_edl(words, silences, media["duration_ms"], cut, filler_spans=filler_spans)
        if max_output_ms:
            edl = eo.limit_edl(edl, max_output_ms)
        edl = eo.snap_edl(edl, media["fps"])
        _write_json(edl_path, edl.to_json())
    edl = eo.Edl.from_json(json.loads(edl_path.read_text()))
    kept = [(i, w) for i, w in eo.remap_words_indexed(edl, words) if i not in filler_indices]
    out_words = [w for _, w in kept]

    checkpoint("captions")
    plan_path = job_dir / "captions.json"
    concat = work / "captions" / "captions.txt"
    if not plan_path.exists() or not concat.exists():
        pages = cs.group_pages(out_words, spec.words_per_page)
        translation = job_dir / "translation.json"
        if translation.exists():
            tdata = json.loads(translation.read_text())
            pages = translated_pages(pages, tdata["lines"], language=tdata.get("language"))
        transcript = " ".join(w.text for w in out_words)
        hook = None
        if options.hook_title and (options.hook_text or transcript):
            hook = cs.Hook(
                options.hook_text or hook_text(transcript, settings, hook_provider), template=options.hook_template
            )
        zooms = eo.plan_zooms(edl, out_words, style=options.zoom_style) if options.zoom else []
        raster = cs.rasterize(
            pages,
            spec,
            edl.duration_ms,
            work / "captions",
            *out_size,
            hook,
            progress=lambda f: report("captions", f, f"drawing captions {f:.0%}"),
        )
        _write_json(
            plan_path,
            {
                "style": spec.id,
                "hook": hook.text if hook else None,
                "hook_template": hook.template if hook else None,
                "applied_caption_emojis": raster.applied_emojis,
                "pages": [
                    {"words": [asdict(w) for w in p.words], "start_ms": p.start_ms, "end_ms": p.end_ms} for p in pages
                ],
                "zooms": [asdict(z) for z in zooms],
            },
        )
    broll_slots: list[broll.BrollSlot] = []
    broll_credits: list[dict] = []
    broll_path = job_dir / "broll.json"
    if (options.broll_frequency or options.broll_manual) and not broll_path.exists():
        fetch = broll_fetch or chain_fetch(library_fetch(asset_dir) if asset_dir else None, broll.stock_fetch(settings))
        if fetch is None:
            log.warning(
                "B-roll requested but no asset library clips or stock provider are configured; continuing without it"
            )
            slots, credits = [], []
        else:
            from dataclasses import replace as _dc_replace

            planned = broll.plan_broll(out_words, edl.duration_ms, options.broll_frequency, options.broll_layout)
            if options.broll_layout_cycle:
                cycle = options.broll_layout_cycle
                planned = [_dc_replace(s, layout=cycle[i % len(cycle)]) for i, s in enumerate(planned)]
            planned = broll.merge_manual(
                planned,
                broll.manual_slots(
                    [m.model_dump() for m in options.broll_manual], edl.duration_ms, options.broll_layout
                ),
            )
            slots, credits = broll.fetch_slots(planned, fetch, work / "broll")
        _write_json(broll_path, broll.slots_to_json(slots, credits))
    if broll_path.exists():
        broll_data = json.loads(broll_path.read_text())
        broll_slots = broll.slots_from_json(broll_data)
        broll_credits = list(broll_data.get("credits") or [])
    plan = json.loads(plan_path.read_text())
    pages = [cs.Page(tuple(eo.Word(**w) for w in p["words"]), p["start_ms"], p["end_ms"]) for p in plan["pages"]]
    zooms = [eo.Zoom(**z) for z in plan["zooms"]]
    page_cues = [Cue(p.text, p.start_ms, p.end_ms - p.start_ms) for p in pages]
    caption_lang = language or "en"
    translation_path = job_dir / "translation.json"
    if translation_path.exists():
        caption_lang = json.loads(translation_path.read_text()).get("language") or caption_lang
    (job_dir / "captions.srt").write_text(to_srt(page_cues), encoding="utf-8")
    (job_dir / "captions.vtt").write_text(to_vtt(page_cues), encoding="utf-8")
    if translation_path.exists():
        (job_dir / "captions.ass").write_text(
            to_ass(page_cues, width=out_size[0], height=out_size[1], language=caption_lang), encoding="utf-8"
        )
        from video_studio.subtitle_quality import validate_subtitles

        _write_json(job_dir / "subtitle_report.json", validate_subtitles(page_cues, language=caption_lang).to_dict())
    labels = json.loads(speakers_path.read_text())["labels"] if speakers_path.exists() else None
    _write_json(
        job_dir / "transcript.json",
        build_transcript(language, out_words, [labels[i] for i, _ in kept] if labels else None),
    )

    checkpoint("render")
    out = job_dir / "output.mp4"
    tl = output_timeline(
        edl,
        pages,
        spec,
        source_sha,
        size=out_size,
        broll_slots=broll_slots,
        broll_credits=broll_credits,
        source_provenance=source_provenance,
    )
    if not out.exists():
        crop = crop_rect(media["width"], media["height"], media.get("subject_center_x", 0.5), options.aspect)
        render_upload(
            source,
            container,
            edl,
            crop,
            eo.zoom_expression(zooms) if zooms else None,
            concat,
            work,
            out,
            timeout,
            media["duration_ms"],
            progress=lambda f: report("render", f, f"encoding {f:.0%}"),
            broll_slots=broll_slots,
            size=out_size,
        )
    _write_json(job_dir / "timeline.json", tl.model_dump(mode="json"))
    if provenance_record is not None:
        _write_json(job_dir / "provenance.json", provenance_record)
    if broll_slots:
        broll_assets = {a.id: a for a in tl.assets if a.id.startswith("broll_")}
        manifest_inserts = []
        for idx, slot in enumerate(broll_slots):
            aid = f"broll_{idx:02d}"
            asset = broll_assets.get(aid)
            if asset is None:
                continue
            manifest_inserts.append(
                {
                    "index": idx,
                    "start_ms": slot.start_ms,
                    "end_ms": slot.end_ms,
                    "duration_ms": slot.end_ms - slot.start_ms,
                    "query": slot.query,
                    "layout": slot.layout,
                    "requested_layout": slot.layout,
                    "source_mode": "manual"
                    if any(m.start_ms == slot.start_ms and m.end_ms == slot.end_ms for m in options.broll_manual)
                    else "auto",
                    "asset_id": aid,
                    "path": asset.path,
                    "sha256": asset.sha256,
                    "provenance": asset.provenance.model_dump(exclude_none=True),
                }
            )
        _write_json(
            job_dir / "broll_manifest.json",
            {
                "frequency": options.broll_frequency,
                "duration_ms": tl.duration_ms,
                "insert_count": len(manifest_inserts),
                "inserts": manifest_inserts,
            },
        )
    from video_studio.finisher import finish_master

    finish = finish_master(settings, out, tl.duration_ms)
    try:
        from video_studio.audio_polish import AudioPolishError, loudnorm_verify_dict, polish_final_mix

        loudnorm_result = polish_final_mix(out, timeout_s=min(timeout, 180))
    except AudioPolishError as exc:
        log.warning("audio polish skipped on caption mix %s: %s", out.name, exc)
        loudnorm_result = None
    summary = verify_output(out, tl)
    if loudnorm_result is not None:
        summary["loudnorm"] = loudnorm_verify_dict(loudnorm_result)
    summary.update(finish)
    summary.update(
        {
            "sha256": _sha256(out),
            "kind": "upload",
            "style": spec.id,
            "language": language,
            "captions": len(pages),
            "words": len(out_words),
            "speakers": json.loads(speakers_path.read_text())["speakers"] if speakers_path.exists() else None,
            "source_duration_ms": media["duration_ms"],
            "removed_ms": edl.removed_ms,
            "cuts": max(0, len(edl.segments) - 1),
            "zooms": sum(1 for z in zooms if z.scale > 1.0),
            "broll": len(broll_slots),
            "applied_caption_emojis": int(plan.get("applied_caption_emojis") or 0),
            "hook": plan["hook"],
            "title": plan["hook"] or first_sentence(" ".join(w.text for w in out_words)) or "Uploaded video",
        }
    )
    _write_json(job_dir / "verify.json", summary)
    on_progress(1.0, "verified")
    return summary


def clean_work(job_dir: Path) -> None:
    shutil.rmtree(job_dir / "work", ignore_errors=True)
