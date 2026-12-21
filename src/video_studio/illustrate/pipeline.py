"""Per-shot cached parallel render pipeline for illustrated-explainer episodes (VS-15-002).

Reuses the existing ``video_studio.render`` FFmpeg segment builder (slow push_in/pull_out/parallax
camera moves), ``video_studio.illustrate.provider`` (doodle SVG kit), and ``ffprobe`` verification
without introducing a second renderer.

Key invariants:
- Offline procedural mode is the default; paid image providers remain strictly opt-in.
- Every shot is keyed by an immutable content hash; changing one shot re-renders only that shot.
- Narration audio files are never edited or sliced; silent chapter cards shift picture time only.
- Contact sheet of all shot mid-frames is generated before the full render.
- Character lock + calibrated vision check run before assembly; a beat below threshold fails the job.
- Output MP4 is verified with ``ffprobe`` (1920x1080, h264, yuv420p, duration within 150 ms of
  narration) and chapters are written into ``metadata.json``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import struct
import subprocess
import wave
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from video_studio.align import Word
from video_studio.illustrate.character import SameCharacterScorer
from video_studio.illustrate.explainer import (
    CharacterConsistencyError,
    CharacterConsistencyResult,
    ExplainerBeat,
    ExplainerPlan,
    HistogramCharacterScorer,
    PlanCheckReport,
    calibrate_character_threshold,
    resolve_cues,
    validate_plan,
    verify_character_consistency,
)
from video_studio.illustrate.provider import SvgKitMediaProvider
from video_studio.illustrate.scenes import (
    build_beat_svg_fragment,
    render_beat_image,
    render_character_reference,
    render_contact_sheet,
)
from video_studio.render import RenderError, _ffmpeg, _segment_cmd
from video_studio.render import probe as _probe_media
from video_studio.timeline import Asset, Provenance, Timeline, VisualClip

IllustrationProvider = Literal["procedural", "doodle"]
DURATION_TOLERANCE_MS = 150


class FfprobeVerification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    width: int
    height: int
    codec_name: str
    pix_fmt: str
    fps: float
    video_duration_ms: int
    audio_codec: str | None = None
    audio_duration_ms: int | None = None
    narration_duration_ms: int
    duration_delta_ms: int
    within_tolerance: bool


class ShotCacheRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    beat_id: str
    cache_key: str
    cache_hit: bool
    segment_path: str
    image_path: str
    image_sha256: str
    frames: int


class ExplainerRenderReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["illustrated-explainer-receipt/1"] = "illustrated-explainer-receipt/1"
    template_id: str
    title: str
    provider: IllustrationProvider
    output_mp4: str
    metadata_json: str
    contact_sheet_png: str | None = None
    contact_sheet_json: str | None = None
    character_reference_png: str
    narration_wav: str
    narration_sha256: str
    voice_untouched: bool = True
    cache_hits: int = Field(ge=0)
    cache_misses: int = Field(ge=0)
    shots: tuple[ShotCacheRecord, ...]
    plan_check: PlanCheckReport
    character_check: CharacterConsistencyResult
    ffprobe: FfprobeVerification
    chapters: tuple[dict[str, Any], ...]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_json_atomic(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def synthesize_tone_wav(out_path: Path, duration_ms: int, *, sample_rate: int = 24000, freq_hz: float = 220.0) -> Path:
    """Create a deterministic audible PCM WAV for offline tests (zero network or external TTS)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(1, round(sample_rate * duration_ms / 1000))
    amp = 6000
    frames = bytearray()
    for i in range(n_samples):
        # Gentle modulated speech-like envelope so the stream is clearly audible without clipping.
        env = 0.5 + 0.5 * math.sin(2.0 * math.pi * 2.5 * i / sample_rate)
        sample = int(amp * env * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        frames.extend(struct.pack("<h", sample))
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return out_path


def wav_duration_ms(path: Path) -> int:
    """Read exact duration of a PCM WAV file in milliseconds."""
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
    if rate <= 0:
        raise ValueError(f"invalid sample rate in {path}")
    return max(1, round(frames * 1000 / rate))


def shot_cache_key(
    beat: ExplainerBeat,
    *,
    style_id: str,
    character_id: str,
    image_sha256: str,
    fps: int,
    canvas: tuple[int, int],
    deterministic: bool = True,
) -> str:
    """Compute an immutable content-addressed cache key for one rendered shot segment."""
    payload = {
        "v": 1,
        "beat_id": beat.beat_id,
        "shot_kind": beat.shot_kind,
        "motion": beat.motion,
        "frames": beat.frames,
        "fps": fps,
        "canvas": list(canvas),
        "style_id": style_id,
        "character_id": character_id,
        "image_sha256": image_sha256,
        "deterministic": deterministic,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _run_ffmpeg(cmd: Sequence[str], timeout_s: int = 300) -> None:
    try:
        subprocess.run(list(cmd), check=True, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise RenderError(f"ffmpeg timed out after {timeout_s}s") from exc
    except subprocess.CalledProcessError as exc:
        tail = (exc.stderr or "")[-1200:]
        raise RenderError(f"ffmpeg exited {exc.returncode}: {tail}") from exc


def ffprobe_verify(
    mp4_path: Path,
    *,
    narration_duration_ms: int,
    expected_duration_ms: int | None = None,
    expected_canvas: tuple[int, int] = (1920, 1080),
    tolerance_ms: int = DURATION_TOLERANCE_MS,
) -> FfprobeVerification:
    """Inspect ``mp4_path`` with ``ffprobe`` and verify resolution, codec, pix_fmt, and duration."""
    if not mp4_path.is_file():
        raise RenderError(f"rendered MP4 not found: {mp4_path}")
    info = _probe_media(mp4_path)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if v_stream is None:
        raise RenderError("rendered MP4 has no video stream")
    width = int(v_stream["width"])
    height = int(v_stream["height"])
    codec_name = str(v_stream.get("codec_name", ""))
    pix_fmt = str(v_stream.get("pix_fmt", ""))

    r_rate = str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "24/1")
    num, _, den = r_rate.partition("/")
    fps = float(num) / float(den) if den and float(den) != 0 else float(num or 24)

    fmt_dur = info.get("format", {}).get("duration")
    v_dur = v_stream.get("duration") or fmt_dur
    video_duration_ms = round(float(v_dur) * 1000) if v_dur is not None else 0
    a_dur = a_stream.get("duration") if a_stream else None
    audio_duration_ms = round(float(a_dur) * 1000) if a_dur is not None else None
    audio_codec = str(a_stream.get("codec_name")) if a_stream else None

    target_ms = expected_duration_ms if expected_duration_ms is not None else narration_duration_ms
    delta_ms = abs(video_duration_ms - target_ms)
    within = delta_ms <= tolerance_ms

    verification = FfprobeVerification(
        width=width,
        height=height,
        codec_name=codec_name,
        pix_fmt=pix_fmt,
        fps=round(fps, 3),
        video_duration_ms=video_duration_ms,
        audio_codec=audio_codec,
        audio_duration_ms=audio_duration_ms,
        narration_duration_ms=narration_duration_ms,
        duration_delta_ms=delta_ms,
        within_tolerance=within,
    )
    if (width, height) != expected_canvas:
        raise RenderError(f"expected canvas {expected_canvas}, ffprobe measured {(width, height)}")
    if codec_name != "h264":
        raise RenderError(f"expected h264 video codec, ffprobe measured {codec_name!r}")
    if pix_fmt != "yuv420p":
        raise RenderError(f"expected yuv420p pixel format, ffprobe measured {pix_fmt!r}")
    if not within:
        raise RenderError(
            f"video duration {video_duration_ms}ms differs from target {target_ms}ms by {delta_ms}ms "
            f"(limit {tolerance_ms}ms)"
        )
    return verification


def _render_single_shot(
    beat: ExplainerBeat,
    image_path: Path,
    image_sha256: str,
    plan: ExplainerPlan,
    cache_dir: Path,
    *,
    deterministic: bool,
    timeout_s: int,
) -> ShotCacheRecord:
    key = shot_cache_key(
        beat,
        style_id=plan.style_profile.id,
        character_id=plan.character_sheet.character_id,
        image_sha256=image_sha256,
        fps=plan.fps,
        canvas=plan.canvas,
        deterministic=deterministic,
    )
    seg_path = cache_dir / f"{beat.beat_id}_{key[:16]}.mp4"
    if seg_path.is_file() and seg_path.stat().st_size > 0:
        return ShotCacheRecord(
            beat_id=beat.beat_id,
            cache_key=key,
            cache_hit=True,
            segment_path=str(seg_path),
            image_path=str(image_path),
            image_sha256=image_sha256,
            frames=beat.frames,
        )

    asset_id = f"img_{beat.beat_id}"
    clip = VisualClip(asset_id=asset_id, start_ms=0, duration_ms=beat.duration_ms, motion=beat.motion)
    mini_tl = Timeline(
        width=plan.canvas[0],
        height=plan.canvas[1],
        fps=plan.fps,
        duration_ms=beat.duration_ms,
        assets=[
            Asset(
                id=asset_id,
                kind="image",
                path=image_path.name,
                sha256=image_sha256,
                provenance=Provenance(source="illustrated-explainer", license="original"),
            )
        ],
        items=[clip],
    )
    tmp_seg = seg_path.with_suffix(f".{os.getpid()}.tmp.mp4")
    cmd = _segment_cmd(
        mini_tl,
        clip,
        image_path,
        "image",
        beat.frames,
        tmp_seg,
        "png_pipe",
        deterministic=deterministic,
    )
    _run_ffmpeg(cmd, timeout_s=timeout_s)
    os.replace(tmp_seg, seg_path)
    return ShotCacheRecord(
        beat_id=beat.beat_id,
        cache_key=key,
        cache_hit=False,
        segment_path=str(seg_path),
        image_path=str(image_path),
        image_sha256=image_sha256,
        frames=beat.frames,
    )


def render_beat_stills(
    plan: ExplainerPlan,
    out_dir: Path,
    *,
    provider: IllustrationProvider = "procedural",
) -> tuple[Path, dict[str, Path]]:
    """Render the episode character reference card and one still PNG per beat."""
    stills_dir = out_dir / "stills"
    stills_dir.mkdir(parents=True, exist_ok=True)
    ref_png = render_character_reference(
        plan.character_sheet,
        plan.style_profile,
        stills_dir / "character_reference.png",
        width=plan.canvas[0],
        height=plan.canvas[1],
    )
    beat_images: dict[str, Path] = {}
    if provider == "doodle":
        fragments = {
            beat.beat_id: build_beat_svg_fragment(beat, plan.style_profile, plan.character_sheet) for beat in plan.beats
        }
        svg_provider = SvgKitMediaProvider(fragments, sheet=plan.character_sheet)
        for idx, beat in enumerate(plan.beats):
            media = svg_provider.fetch(beat.beat_id, idx, stills_dir, plan.canvas[0], plan.canvas[1])
            beat_images[beat.beat_id] = media.path
    elif provider == "procedural":
        for beat in plan.beats:
            img_path = stills_dir / f"{beat.beat_id}.png"
            render_beat_image(
                beat,
                plan.style_profile,
                plan.character_sheet,
                img_path,
                width=plan.canvas[0],
                height=plan.canvas[1],
            )
            beat_images[beat.beat_id] = img_path
    else:
        raise ValueError(f"unsupported offline illustration provider {provider!r}; paid providers are opt-in only")
    return ref_png, beat_images


def render_episode(
    plan: ExplainerPlan,
    out_dir: Path,
    *,
    narration_wav: Path | None = None,
    measured_words: Sequence[Word] | None = None,
    provider: IllustrationProvider = "procedural",
    scorer: SameCharacterScorer | None = None,
    threshold: float | None = None,
    reference_frames: Sequence[Path] | None = None,
    concurrency: int = 4,
    skip_contact_sheet: bool = False,
    deterministic: bool = True,
    timeout_s: int = 300,
) -> ExplainerRenderReceipt:
    """Validate, check character consistency, contact-sheet, parallel-render with cache, mux, and ffprobe."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Resolve cue words if measured word timings were supplied, then run pre-render plan checks.
    active_plan = resolve_cues(plan, measured_words) if measured_words is not None else plan
    plan_check = validate_plan(active_plan, measured_words=measured_words)
    if not plan_check.passed:
        summary = "; ".join(f"{e.code}: {e.message}" for e in plan_check.errors[:5])
        raise ValueError(f"plan check failed before render: {summary}")

    # 2. Ensure immutable narration audio file exists (never edit or slice caller's voice file).
    if narration_wav is not None:
        wav_path = Path(narration_wav)
        if not wav_path.is_file():
            raise FileNotFoundError(f"narration WAV not found: {wav_path}")
        narration_ms = wav_duration_ms(wav_path)
    else:
        wav_path = out_dir / "narration.wav"
        narration_ms = active_plan.narration_duration_ms
        if not wav_path.is_file() or wav_duration_ms(wav_path) != narration_ms:
            synthesize_tone_wav(wav_path, narration_ms)
    narration_sha_before = _sha256_file(wav_path)

    # 3. Render beat illustrations & episode character reference card.
    ref_png, beat_images = render_beat_stills(active_plan, out_dir, provider=provider)

    # 4. Character consistency vision check against threshold calibrated on reference frames.
    active_scorer: SameCharacterScorer = scorer if scorer is not None else HistogramCharacterScorer()
    if threshold is not None:
        calibrated_threshold = threshold
    elif reference_frames:
        calibrated_threshold = calibrate_character_threshold(reference_frames, active_scorer)
    else:
        # Calibrate against the episode character reference card with a conservative offline floor.
        calibrated_threshold = calibrate_character_threshold([ref_png], active_scorer, margin=0.55, floor=0.35)

    character_check = verify_character_consistency(
        ref_png,
        beat_images,
        active_scorer,
        threshold=calibrated_threshold,
    )
    if not character_check.passed:
        raise CharacterConsistencyError(character_check)

    # 5. Generate contact sheet of every shot's mid-frame before full render.
    contact_sheet_png: str | None = None
    contact_sheet_json: str | None = None
    if not skip_contact_sheet:
        cs_png = out_dir / "contact_sheet.png"
        cs_json = out_dir / "contact_sheet.json"
        render_contact_sheet(active_plan.beats, beat_images, cs_png, manifest_path=cs_json)
        contact_sheet_png = str(cs_png)
        contact_sheet_json = str(cs_json)

    # 6. Parallel per-shot render with immutable cache & resume.
    cache_dir = out_dir / "cache" / "shots"
    cache_dir.mkdir(parents=True, exist_ok=True)
    image_hashes = {bid: _sha256_file(path) for bid, path in beat_images.items()}

    workers = max(1, min(concurrency, len(active_plan.beats)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                _render_single_shot,
                beat,
                beat_images[beat.beat_id],
                image_hashes[beat.beat_id],
                active_plan,
                cache_dir,
                deterministic=deterministic,
                timeout_s=timeout_s,
            )
            for beat in active_plan.beats
        ]
        shot_records = tuple(f.result() for f in futures)

    # 7. Assemble cached shot segments and mux untouched narration audio.
    concat_file = out_dir / "concat_shots.txt"
    concat_file.write_text(
        "".join(f"file '{Path(rec.segment_path).resolve()}'\n" for rec in shot_records),
        encoding="utf-8",
    )
    base_video = out_dir / "base_video.mp4"
    _run_ffmpeg(
        [
            _ffmpeg(),
            "-hide_banner",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-c",
            "copy",
            str(base_video),
        ],
        timeout_s=timeout_s,
    )

    # In shift mode, leading silent chapter card shifts audio start via adelay without editing the WAV.
    leading_silent_ms = 0
    if active_plan.chapter_card_mode == "shift":
        for beat in active_plan.beats:
            if beat.silent_card:
                leading_silent_ms += beat.duration_ms
            else:
                break

    output_mp4 = out_dir / "output.mp4"
    tmp_mp4 = out_dir / f".output.{os.getpid()}.tmp.mp4"
    audio_filters: list[str] = []
    if leading_silent_ms > 0:
        audio_filters.append(f"adelay={leading_silent_ms}|{leading_silent_ms}")
    # Pad tail silence gently if video is longer (e.g. shift mode chapter cards); never cut the voice.
    total_video_ms = sum(round(b.frames * 1000 / active_plan.fps) for b in active_plan.beats)
    if total_video_ms > narration_ms + leading_silent_ms:
        audio_filters.append(f"apad=whole_dur={total_video_ms / 1000:.6f}")

    mux_cmd = [
        _ffmpeg(),
        "-hide_banner",
        "-y",
        "-i",
        str(base_video),
        "-i",
        str(wav_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
    ]
    if audio_filters:
        mux_cmd += ["-af", ",".join(audio_filters)]
    mux_cmd += [
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-ar",
        "44100",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(tmp_mp4),
    ]
    _run_ffmpeg(mux_cmd, timeout_s=timeout_s)
    os.replace(tmp_mp4, output_mp4)

    narration_sha_after = _sha256_file(wav_path)
    if narration_sha_before != narration_sha_after:
        raise RenderError("narration audio file was modified during render")

    # 8. Verify MP4 with ffprobe.
    expected_ms = narration_ms if active_plan.chapter_card_mode == "overlay" else total_video_ms
    probe = ffprobe_verify(
        output_mp4,
        narration_duration_ms=narration_ms,
        expected_duration_ms=expected_ms,
        expected_canvas=active_plan.canvas,
    )

    # 9. Write metadata.json (with chapters from script outline) and render_receipt.json.
    chapters_out = tuple(
        {
            "chapter_id": ch.chapter_id,
            "title": ch.title,
            "start_ms": ch.start_ms,
            "end_ms": ch.end_ms,
            "beat_ids": list(ch.beat_ids),
        }
        for ch in active_plan.chapters
    )
    metadata_path = out_dir / "metadata.json"
    _write_json_atomic(
        metadata_path,
        {
            "title": active_plan.title,
            "template_id": active_plan.template_id,
            "style_profile_id": active_plan.style_profile.id,
            "character_id": active_plan.character_sheet.character_id,
            "canvas": list(active_plan.canvas),
            "fps": active_plan.fps,
            "chapter_card_mode": active_plan.chapter_card_mode,
            "duration_ms": probe.video_duration_ms,
            "narration_duration_ms": narration_ms,
            "chapters": list(chapters_out),
            "ffprobe": probe.model_dump(mode="json"),
            "character_check": character_check.model_dump(mode="json"),
            "plan_check": plan_check.model_dump(mode="json"),
            "contact_sheet": contact_sheet_png,
        },
    )

    receipt = ExplainerRenderReceipt(
        template_id=active_plan.template_id,
        title=active_plan.title,
        provider=provider,
        output_mp4=str(output_mp4),
        metadata_json=str(metadata_path),
        contact_sheet_png=contact_sheet_png,
        contact_sheet_json=contact_sheet_json,
        character_reference_png=str(ref_png),
        narration_wav=str(wav_path),
        narration_sha256=narration_sha_before,
        voice_untouched=True,
        cache_hits=sum(1 for r in shot_records if r.cache_hit),
        cache_misses=sum(1 for r in shot_records if not r.cache_hit),
        shots=shot_records,
        plan_check=plan_check,
        character_check=character_check,
        ffprobe=probe,
        chapters=chapters_out,
    )
    _write_json_atomic(out_dir / "render_receipt.json", receipt.model_dump(mode="json"))
    return receipt
