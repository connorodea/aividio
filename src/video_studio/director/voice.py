"""Voice stage: synthesize each line with the template's voice, trim edge silence, measure the pace, normalise
loudness. A pace outside 140-160 wpm is re-synthesised at a corrected speed (the gate's feedback carries it)."""

import hashlib
import shutil
import subprocess
import wave
from pathlib import Path

from video_studio.director import prompts
from video_studio.director.context import Ctx, checked
from video_studio.director.measure import integrated_loudness
from video_studio.director.models import GateResult, Voice, VoiceLine
from video_studio.providers.base import ProviderError

TARGET_LUFS = -16.0
LUFS_TOLERANCE = 1.5
GAP_IN_BEAT_MS = 120
GAP_BETWEEN_BEATS_MS = 320
SHORT_GAP_IN_BEAT_MS = 100
SHORT_GAP_BETWEEN_BEATS_MS = 220
RATE = 22050
# Kokoro's measured pace at speed 1.0 on plain English (docs/pipeline/DIAGNOSIS.md: 165-179 written wpm).
KOKORO_BASE_WPM = 172.0
SPEED_RANGE = (0.7, 1.4)


def _ffmpeg(args: list[str]) -> None:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise ProviderError("ffmpeg is not installed", retryable=False)
    try:
        proc = subprocess.run(
            [exe, "-hide_banner", "-loglevel", "error", "-y", *args], capture_output=True, timeout=300
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError("ffmpeg audio step timed out after 300 s", retryable=True) from exc
    if proc.returncode != 0:
        raise ProviderError(f"ffmpeg audio step failed: {proc.stderr.decode(errors='replace')[-300:]}", retryable=False)


def trim(src: Path, dest: Path) -> Path:
    """Remove leading/trailing silence and normalise the format (mono 22.05 kHz 16-bit) so lines concatenate."""
    edge = "silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.04"
    _ffmpeg(
        [
            "-i",
            str(src),
            "-af",
            f"{edge},areverse,{edge},areverse",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-c:a",
            "pcm_s16le",
            str(dest),
        ]
    )
    return dest


def wav_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        return round(w.getnframes() * 1000 / w.getframerate())


def concat(parts: list[Path], gaps_ms: list[int], out: Path) -> list[tuple[int, int]]:
    """Join same-format WAVs with the given silence after each part (last gap ignored); returns (start, dur) ms."""
    spans = []
    with wave.open(str(parts[0]), "rb") as first:
        params = first.getparams()
    frame_bytes = params.sampwidth * params.nchannels
    cursor = 0
    with wave.open(str(out), "wb") as dst:
        dst.setnchannels(params.nchannels)
        dst.setsampwidth(params.sampwidth)
        dst.setframerate(params.framerate)
        for i, part in enumerate(parts):
            with wave.open(str(part), "rb") as w:
                frames = w.readframes(w.getnframes())
                n = w.getnframes()
            spans.append((round(cursor * 1000 / params.framerate), round(n * 1000 / params.framerate)))
            dst.writeframes(frames)
            cursor += n
            if i < len(parts) - 1:
                gap = params.framerate * gaps_ms[i] // 1000
                dst.writeframes(b"\x00" * frame_bytes * gap)
                cursor += gap
    return spans


def voice_for(ctx: Ctx) -> str | None:
    from video_studio.voices import template_voice

    return ctx.deps.voice or template_voice(ctx.settings, ctx.template)


def target_wpm(ctx: Ctx) -> float:
    """The template's pace, kept 3 wpm inside the gate's range: the voice lands within a few wpm of its target."""
    lo, hi = prompts.WPM_RANGE
    return float(min(max(ctx.template.tts_words_per_minute, lo + 3), hi - 3))


def run_voice(ctx: Ctx, feedback: str) -> Voice:
    from video_studio.director.shots import final_script

    script = final_script(ctx)
    previous = ctx.artifacts.get("voice")
    target = target_wpm(ctx)
    if isinstance(previous, Voice) and previous.wpm > 0:  # a retry corrects the speed by the measured error
        speed = previous.speed * target / previous.wpm
    else:
        speed = target / KOKORO_BASE_WPM
    speed = round(min(max(speed, SPEED_RANGE[0]), SPEED_RANGE[1]), 3)
    voice = voice_for(ctx)
    tts = ctx.deps.tts(voice, speed)
    audio = ctx.job_dir / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    parts, gaps = [], []
    for i, line in enumerate(script.lines):
        ctx.note("voice", i / len(script.lines), f"line {i + 1}/{len(script.lines)}")
        raw = tts.synthesize(line.spoken, audio / f"raw_{i:02d}.wav")
        part = trim(raw, audio / f"line_{i:02d}.wav")
        if wav_ms(part) <= 0:
            raise ProviderError(f"the voice produced no audio for line {i}", retryable=True)
        parts.append(part)
        nxt = script.lines[i + 1].beat if i + 1 < len(script.lines) else line.beat
        from video_studio.templates import is_short_form

        if is_short_form(ctx.template):
            gaps.append(SHORT_GAP_IN_BEAT_MS if nxt == line.beat else SHORT_GAP_BETWEEN_BEATS_MS)
        else:
            gaps.append(GAP_IN_BEAT_MS if nxt == line.beat else GAP_BETWEEN_BEATS_MS)
    raw_all = audio / "narration_raw.wav"
    spans = concat(parts, gaps, raw_all)
    out = audio / "narration.wav"
    _ffmpeg(
        [
            "-i",
            str(raw_all),
            "-af",
            f"loudnorm=I={TARGET_LUFS}:TP=-1.5:LRA=11",
            "-ac",
            "1",
            "-ar",
            str(RATE),
            "-c:a",
            "pcm_s16le",
            str(out),
        ]
    )
    words = sum(len(line.spoken.split()) for line in script.lines)
    speech_ms = sum(d for _, d in spans)
    lines = [
        VoiceLine(
            beat=line.beat,
            file=str(p.relative_to(ctx.job_dir)),
            start_ms=s,
            duration_ms=d,
            words=len(line.spoken.split()),
        )
        for line, p, (s, d) in zip(script.lines, parts, spans, strict=True)
    ]
    return Voice(
        voice=voice,
        speed=speed,
        engine=getattr(tts, "active", tts).name,
        wpm=round(words / speech_ms * 60000, 1),
        loudness_lufs=round(integrated_loudness(out), 2),
        file=str(out.relative_to(ctx.job_dir)),
        sha256=hashlib.sha256(out.read_bytes()).hexdigest(),
        lines=lines,
    )


def gate_voice(ctx: Ctx, v: Voice) -> GateResult:
    lo, hi = prompts.WPM_RANGE
    problems = []
    if not lo <= v.wpm <= hi:
        problems.append(f"measured pace {v.wpm:.0f} wpm is outside {lo}-{hi} wpm (speed {v.speed})")
    if abs(v.loudness_lufs - TARGET_LUFS) > LUFS_TOLERANCE:
        problems.append(f"narration loudness {v.loudness_lufs:.1f} LUFS, expected {TARGET_LUFS:.0f}±{LUFS_TOLERANCE}")
    narration_ms = wav_ms(ctx.job_dir / v.file)
    end = v.lines[-1].start_ms + v.lines[-1].duration_ms
    if abs(narration_ms - end) > 60:
        problems.append(f"normalised narration is {narration_ms} ms but the lines end at {end} ms")
    return checked(problems)
