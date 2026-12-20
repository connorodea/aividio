"""Per-scene narration QC, Whisper word alignment, transcript-vs-script diff, pace/loudness
normalization, procedural SFX, and multi-act side-chain ducked master audio mix.

Implements Fable 5.2 learnings (d), (e), and (f):
  - Per-scene narration + word timestamps so visuals cue on the exact spoken word.
  - Transcript-vs-script diff per scene catching skipped/garbled lines and TTS reading style prompts aloud.
  - Per-scene pace normalize toward 132-158 wpm (max +-13% pitch-preserving time-stretch) with rescaled
    word timestamps, plus per-scene -17 LUFS normalization.
  - Master mix: VO bus (HPF + compression + presence EQ), distinct music bed per story act (never one
    long track), side-chain ducking under VO with `apad` so music never ends early, procedural NumPy/math
    SFX on reveals (zero licensing), and loudnorm targeting -14.0 LUFS / -1.2 dBTP.
"""

from __future__ import annotations

import math
import re
import struct
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from video_studio import audio_polish, proc
from video_studio.agentic_director.models import AudioQCReport, SceneAudioQC, StoryboardScene


def media_timeout(base_s: float) -> float:
    """Scale an ffmpeg/ffprobe time limit for loaded machines.

    Live run 4 (2026-12-14) died when a 120 s limit expired on a VO concat under load ~100.
    VS_AGENTIC_DIRECTOR_TIMEOUT_SCALE (default 5) multiplies every Director media-tool limit.
    """
    import os

    try:
        scale = float(os.environ.get("VS_AGENTIC_DIRECTOR_TIMEOUT_SCALE", "5"))
    except ValueError:
        scale = 5.0
    return float(base_s) * max(1.0, scale)


TARGET_WPM_MIN = 132.0
TARGET_WPM_MAX = 158.0
TARGET_WPM_MID = 145.0
MAX_STRETCH_DELTA = 0.13  # max +-13% pitch-preserving time-stretch
SCENE_TARGET_LUFS = -17.0
MASTER_TARGET_LUFS = audio_polish.DEFAULT_TARGET_LUFS
MASTER_TARGET_DBTP = -1.2
SAMPLE_RATE = 48000

_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_STYLE_LEAK_PHRASES: tuple[str, ...] = (
    "documentary narrator",
    "calm tone",
    "speak calmly",
    "voiceover style",
    "narrator voice",
    "authoritative tone",
    "style instructions",
)


@dataclass(frozen=True)
class TranscriptDiffResult:
    match_ratio: float
    missing_words: list[str]
    extra_words: list[str]
    spoken_style_prompt_detected: bool
    passed: bool


def _tokenize(text: str) -> list[str]:
    return [m.group(0).lower() for m in _WORD_RE.finditer(text or "")]


def diff_transcript_vs_script(
    script_text: str,
    transcript_text: str,
    *,
    style_instructions: str | None = None,
    min_match_ratio: float = 0.80,
) -> TranscriptDiffResult:
    """Compare Whisper transcript against ground-truth script to catch skipped lines & spoken style prompts."""
    script_words = _tokenize(script_text)
    trans_words = _tokenize(transcript_text)
    trans_lower = (transcript_text or "").lower()
    script_lower = (script_text or "").lower()

    # Check whether TTS accidentally read style instructions aloud.
    leaked = False
    for phrase in _STYLE_LEAK_PHRASES:
        if phrase in trans_lower and phrase not in script_lower:
            leaked = True
            break
    if not leaked and style_instructions:
        style_tokens = [t for t in _tokenize(style_instructions) if len(t) >= 5 and t not in set(script_words)]
        if len(style_tokens) >= 2:
            hits = sum(1 for tok in style_tokens if tok in set(trans_words))
            if hits >= 2:
                leaked = True

    if not script_words:
        return TranscriptDiffResult(1.0, [], trans_words, leaked, not leaked)

    trans_counts: dict[str, int] = {}
    for w in trans_words:
        trans_counts[w] = trans_counts.get(w, 0) + 1

    missing: list[str] = []
    matched = 0
    for w in script_words:
        if trans_counts.get(w, 0) > 0:
            trans_counts[w] -= 1
            matched += 1
        else:
            missing.append(w)

    extra = [w for w, count in trans_counts.items() if count > 0]
    ratio = matched / max(1, len(script_words))
    passed = (ratio >= min_match_ratio) and (not leaked)
    return TranscriptDiffResult(
        match_ratio=round(ratio, 4),
        missing_words=missing,
        extra_words=extra,
        spoken_style_prompt_detected=leaked,
        passed=passed,
    )


def compute_pace_stretch(
    raw_wpm: float,
    *,
    target_min: float = TARGET_WPM_MIN,
    target_max: float = TARGET_WPM_MAX,
    max_delta: float = MAX_STRETCH_DELTA,
) -> tuple[float, float]:
    """Return `(stretch_factor, normalized_wpm)` where stretch_factor > 1 speeds up and is clamped to +-13%."""
    if raw_wpm <= 0:
        return 1.0, TARGET_WPM_MID
    if target_min <= raw_wpm <= target_max:
        return 1.0, round(raw_wpm, 2)
    desired = target_min / raw_wpm if raw_wpm < target_min else target_max / raw_wpm
    clamped = min(1.0 + max_delta, max(1.0 - max_delta, desired))
    return round(clamped, 4), round(raw_wpm * clamped, 2)


def rescale_word_timings(word_timings: list[dict[str, Any]], stretch_factor: float) -> list[dict[str, Any]]:
    """Rescale Whisper word timestamps after `atempo=stretch_factor` so visuals stay synced to spoken words."""
    factor = max(0.5, float(stretch_factor))
    scaled: list[dict[str, Any]] = []
    for item in word_timings:
        scaled.append(
            {
                "word": item["word"],
                "start_s": round(float(item["start_s"]) / factor, 4),
                "end_s": round(float(item["end_s"]) / factor, 4),
            }
        )
    return scaled


def synthesize_deterministic_speech_wav(
    text: str,
    out_path: Path,
    *,
    wpm: float = 148.0,
    sample_rate: int = SAMPLE_RATE,
) -> tuple[Path, list[dict[str, Any]], float]:
    """Generate a clean deterministic speech-cadence WAV + word timings for offline/test runs."""
    words = _tokenize(text) or ["scene"]
    sec_per_word = 60.0 / max(80.0, wpm)
    total_dur = max(1.2, len(words) * sec_per_word)
    n_samples = int(total_dur * sample_rate)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Synthesize gentle speech-like modulated formants (160Hz + 320Hz with syllable envelope)
    frames = bytearray()
    word_timings: list[dict[str, Any]] = []
    for idx, word in enumerate(words):
        start_s = round(idx * sec_per_word, 4)
        end_s = round((idx + 0.85) * sec_per_word, 4)
        word_timings.append({"word": word, "start_s": start_s, "end_s": end_s})

    for i in range(n_samples):
        t = i / sample_rate
        syllable_env = 0.55 + 0.45 * math.sin(2.0 * math.pi * 3.8 * t)
        # Brief fade at boundaries
        edge = min(1.0, t / 0.04, max(0.0, (total_dur - t) / 0.04))
        sig = (
            (
                0.22 * math.sin(2.0 * math.pi * 165.0 * t)
                + 0.11 * math.sin(2.0 * math.pi * 330.0 * t)
                + 0.05 * math.sin(2.0 * math.pi * 660.0 * t)
            )
            * syllable_env
            * edge
        )
        sample = max(-32767, min(32767, int(sig * 32767)))
        frames.extend(struct.pack("<h", sample))

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))

    return out_path, word_timings, round(total_dur, 4)


def synthesize_procedural_sfx(
    kind: str,
    out_path: Path,
    *,
    duration_s: float = 0.65,
    sample_rate: int = SAMPLE_RATE,
) -> Path:
    """Synthesize zero-license procedural SFX (`sub_boom`, `tick`, `whoosh`) using pure math (Fable f)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = max(1, int(duration_s * sample_rate))
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        p = t / max(1e-6, duration_s)
        if kind == "sub_boom":
            freq = 95.0 * (1.0 - 0.55 * p)
            env = math.exp(-5.0 * p) * min(1.0, t / 0.015)
            val = 0.45 * math.sin(2.0 * math.pi * freq * t) * env
        elif kind == "tick":
            env = math.exp(-32.0 * p)
            val = 0.30 * math.sin(2.0 * math.pi * 1200.0 * t) * env
        else:  # whoosh
            env = math.sin(math.pi * p) ** 2
            freq = 240.0 + 380.0 * p
            val = 0.18 * math.sin(2.0 * math.pi * freq * t) * env
        sample = max(-32767, min(32767, int(val * 32767)))
        frames.extend(struct.pack("<h", sample))

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return out_path


def synthesize_act_music_bed(
    act_index: int,
    mood: str,
    duration_s: float,
    out_path: Path,
    *,
    sample_rate: int = SAMPLE_RATE,
) -> Path:
    """Synthesize a distinct, license-free harmonic instrumental music bed per story act."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Distinct musical chord root per act so the video evolves across acts (never one flat loop).
    act_chords = {
        1: (110.0, 164.81, 220.0),  # A minor curious/investigative
        2: (130.81, 196.0, 246.94),  # C major7 analytical tension
        3: (146.83, 220.0, 293.66),  # D warm resolving
    }
    f1, f2, f3 = act_chords.get(act_index, act_chords[((act_index - 1) % 3) + 1])
    dur = max(1.0, duration_s)
    n_samples = int(dur * sample_rate)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        fade_in = min(1.0, t / 0.4)
        fade_out = min(1.0, max(0.0, (dur - t) / 0.5))
        pulse = 0.75 + 0.25 * math.sin(2.0 * math.pi * 0.5 * t)
        sig = (
            (
                0.12 * math.sin(2.0 * math.pi * f1 * t)
                + 0.08 * math.sin(2.0 * math.pi * f2 * t)
                + 0.05 * math.sin(2.0 * math.pi * f3 * t)
            )
            * fade_in
            * fade_out
            * pulse
        )
        s = max(-32767, min(32767, int(sig * 32767)))
        frames.extend(struct.pack("<hh", s, s))

    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))
    return out_path


def measure_loudness(audio_path: Path, *, timeout_s: float = 60.0) -> tuple[float | None, float | None]:
    """Measure integrated LUFS and true peak (dBTP) via the shared ``video_studio.audio_polish`` engine."""
    try:
        measured = audio_polish.measure_loudness(
            audio_path,
            target_i=MASTER_TARGET_LUFS,
            target_tp=MASTER_TARGET_DBTP,
            target_lra=audio_polish.DEFAULT_TARGET_LRA,
            timeout_s=max(1, int(math.ceil(timeout_s))),
        )
    except audio_polish.AudioPolishError:
        return None, None
    if measured.is_silent:
        return None, None
    return round(measured.input_i, 2), round(measured.input_tp, 2)


def normalize_scene_audio(
    scene: StoryboardScene,
    raw_wav: Path,
    word_timings: list[dict[str, Any]],
    transcript_text: str,
    out_wav: Path,
    *,
    style_instructions: str | None = None,
    raw_duration_s: float,
    timeout_s: float = 60.0,
    attempts: int = 1,
    rerecord_reasons: list[str] | None = None,
    tts_provider: str | None = None,
    tts_request_id: str | None = None,
    asr_provider: str | None = None,
    asr_request_id: str | None = None,
) -> tuple[Path, list[dict[str, Any]], float, SceneAudioQC]:
    """Per-scene Audio QC: transcript diff, pace normalize (132-158 wpm, max +-13%), and -17 LUFS gain."""
    diff = diff_transcript_vs_script(
        scene.narration_text,
        transcript_text,
        style_instructions=style_instructions,
    )
    word_count = max(1, len(_tokenize(scene.narration_text)))
    raw_wpm = (word_count / max(0.25, raw_duration_s)) * 60.0
    stretch, norm_wpm = compute_pace_stretch(raw_wpm)
    scaled_timings = rescale_word_timings(word_timings, stretch)
    new_duration = round(raw_duration_s / stretch, 4)

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    paced_wav = out_wav.with_name(f"{out_wav.stem}.paced{out_wav.suffix}")
    filters = [
        "silenceremove=start_periods=1:start_silence=0.05:start_threshold=-55dB",
    ]
    if abs(stretch - 1.0) > 1e-4:
        filters.append(f"atempo={stretch:.4f}")

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(raw_wav),
        "-af",
        ",".join(filters),
        "-ar",
        str(SAMPLE_RATE),
        "-ac",
        "1",
        "-c:a",
        "pcm_s16le",
        str(paced_wav),
    ]
    res = proc.run_bounded(cmd, timeout=media_timeout(timeout_s), cpu_limit=True, text=True)
    if res.returncode != 0 or not paced_wav.is_file():
        raise RuntimeError(f"Scene audio QC ffmpeg failed for {scene.scene_id}: {res.stderr[-300:]}")

    try:
        norm_result = audio_polish.normalize_loudness(
            paced_wav,
            out_wav,
            target_i=SCENE_TARGET_LUFS,
            target_tp=-1.5,
            target_lra=7.0,
            sample_rate=SAMPLE_RATE,
            timeout_s=max(1, int(math.ceil(timeout_s))),
        )
    finally:
        paced_wav.unlink(missing_ok=True)

    measured_lufs = None if norm_result.after.is_silent else round(norm_result.after.input_i, 2)
    qc = SceneAudioQC(
        scene_id=scene.scene_id,
        raw_wpm=round(raw_wpm, 2),
        normalized_wpm=norm_wpm,
        stretch_factor=stretch,
        target_lufs=SCENE_TARGET_LUFS,
        measured_lufs=measured_lufs,
        transcript_match_ratio=diff.match_ratio,
        missing_words=diff.missing_words,
        spoken_style_prompt_detected=diff.spoken_style_prompt_detected,
        passed=diff.passed,
        attempts=max(1, int(attempts)),
        rerecord_reasons=list(rerecord_reasons or []),
        tts_provider=tts_provider,
        tts_request_id=tts_request_id,
        asr_provider=asr_provider,
        asr_request_id=asr_request_id,
    )
    return out_wav, scaled_timings, new_duration, qc


def mix_master_audio(
    scene_wavs: list[tuple[StoryboardScene, Path, float]],
    out_master_wav: Path,
    *,
    work_dir: Path,
    voice_model: str,
    voice_id: str,
    voice_is_stock: bool,
    single_model_consistent: bool,
    scene_qcs: list[SceneAudioQC],
    timeout_s: float = 120.0,
    music_bed_fn: Callable[[int, str, float, Path], dict[str, Any]] | None = None,
    include_music: bool = True,
) -> tuple[Path, AudioQCReport]:
    """Build the master audio mix: VO bus + multi-act music beds + side-chain ducking + apad + SFX + -14 LUFS."""
    work_dir.mkdir(parents=True, exist_ok=True)
    out_master_wav.parent.mkdir(parents=True, exist_ok=True)

    # 1. Concatenate per-scene normalized VO into one continuous VO track & compute act spans + SFX reveal timestamps
    concat_vo = work_dir / "vo_concat.txt"
    vo_lines = [f"file '{p.as_posix()}'" for _, p, _ in scene_wavs]
    concat_vo.write_text("\n".join(vo_lines) + "\n", encoding="utf-8")

    vo_raw = work_dir / "vo_raw.wav"
    res = proc.run_bounded(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_vo),
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(vo_raw),
        ],
        timeout=media_timeout(timeout_s),
        cpu_limit=True,
        text=True,
    )
    if res.returncode != 0:
        raise RuntimeError(f"VO concat failed: {res.stderr[-300:]}")

    # Compute act boundaries & procedural SFX cues
    cursor = 0.0
    act_spans: dict[int, dict[str, Any]] = {}
    sfx_cues: list[dict[str, Any]] = []
    for scene, _, dur in scene_wavs:
        act = scene.act_index
        if act not in act_spans:
            act_spans[act] = {"act_index": act, "mood": scene.act_mood, "start_s": cursor, "end_s": cursor + dur}
        else:
            act_spans[act]["end_s"] = cursor + dur
        if scene.kind == "code_graphics":
            sfx_cues.append({"scene_id": scene.scene_id, "kind": "sub_boom", "at_s": round(cursor + 0.12, 3)})
        else:
            sfx_cues.append({"scene_id": scene.scene_id, "kind": "whoosh", "at_s": round(cursor, 3)})
        cursor += dur
    total_dur = max(1.0, cursor)

    # 2. Generate or synthesize distinct music bed per act (Fable f/step 10: music beds per story act, never one track)
    act_beds: list[dict[str, Any]] = []
    bed_paths: list[Path] = []
    music_full = work_dir / "music_full.wav"
    if include_music:
        for act_idx in sorted(act_spans):
            span = act_spans[act_idx]
            bed_dur = max(1.0, (span["end_s"] - span["start_s"]) + 0.6)
            bed_path = work_dir / f"music_act_{act_idx}.wav"
            bed_meta: dict[str, Any] = {}
            if music_bed_fn is not None:
                bed_meta = dict(music_bed_fn(act_idx, span["mood"], bed_dur, bed_path) or {})
            else:
                synthesize_act_music_bed(act_idx, span["mood"], bed_dur, bed_path)
            bed_paths.append(bed_path)
            entry = {
                "act_index": act_idx,
                "mood": span["mood"],
                "start_s": round(span["start_s"], 3),
                "end_s": round(span["end_s"], 3),
                "path": str(bed_path),
            }
            entry.update(bed_meta)
            act_beds.append(entry)

        music_concat_txt = work_dir / "music_concat.txt"
        music_concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in bed_paths) + "\n", encoding="utf-8")
        res = proc.run_bounded(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(music_concat_txt),
                "-t",
                f"{total_dur + 0.5:.3f}",
                "-ar",
                str(SAMPLE_RATE),
                "-ac",
                "2",
                "-c:a",
                "pcm_s16le",
                str(music_full),
            ],
            timeout=media_timeout(timeout_s),
            cpu_limit=True,
            text=True,
        )
        if res.returncode != 0:
            raise RuntimeError(f"Music concat failed: {res.stderr[-300:]}")

    # 3. Synthesize one procedural SFX accent and mix VO bus + side-chain ducked music (with apad!) + SFX,
    # then run final EBU R128 loudness normalization via the shared ``video_studio.audio_polish`` engine.
    sfx_boom = synthesize_procedural_sfx("sub_boom", work_dir / "sfx_boom.wav")
    first_delay_ms = int(round((sfx_cues[0]["at_s"] if sfx_cues else 0.1) * 1000))
    pre_norm_wav = work_dir / "master_pre_norm.wav"

    if include_music:
        # VO chain (HPF 80Hz, 2.5:1 comp, presence EQ) + apad so sidechaincompress NEVER terminates music early!
        filter_complex = (
            f"[0:a]highpass=f=80,acompressor=threshold=-18dB:ratio=2.5:attack=15:release=180,"
            f"equalizer=f=3200:t=q:w=1.2:g=2,apad=pad_dur=0.5,asplit=2[vo_mix][vo_sc];"
            f"[1:a]volume=-13.5dB[mus_bed];"
            f"[mus_bed][vo_sc]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=250[mus_duck];"
            f"[2:a]aformat=channel_layouts=stereo,adelay={first_delay_ms}|{first_delay_ms},volume=-10dB[sfx_in];"
            f"[vo_mix][mus_duck][sfx_in]amix=inputs=3:duration=first:normalize=0,"
            f"atrim=duration={total_dur:.3f}[outa]"
        )
        mix_inputs = ["-i", str(vo_raw), "-i", str(music_full), "-i", str(sfx_boom)]
    else:
        filter_complex = (
            f"[0:a]highpass=f=80,acompressor=threshold=-18dB:ratio=2.5:attack=15:release=180,"
            f"equalizer=f=3200:t=q:w=1.2:g=2,apad=pad_dur=0.5[vo_mix];"
            f"[1:a]aformat=channel_layouts=stereo,adelay={first_delay_ms}|{first_delay_ms},volume=-10dB[sfx_in];"
            f"[vo_mix][sfx_in]amix=inputs=2:duration=first:normalize=0,"
            f"atrim=duration={total_dur:.3f}[outa]"
        )
        mix_inputs = ["-i", str(vo_raw), "-i", str(sfx_boom)]

    res = proc.run_bounded(
        [
            "ffmpeg",
            "-y",
            *mix_inputs,
            "-filter_complex",
            filter_complex,
            "-map",
            "[outa]",
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(pre_norm_wav),
        ],
        timeout=media_timeout(timeout_s),
        cpu_limit=True,
        text=True,
    )
    if res.returncode != 0 or not pre_norm_wav.is_file():
        raise RuntimeError(f"Master audio mix failed: {res.stderr[-400:]}")

    norm_result = audio_polish.normalize_loudness(
        pre_norm_wav,
        out_master_wav,
        target_i=MASTER_TARGET_LUFS,
        target_tp=MASTER_TARGET_DBTP,
        target_lra=7.0,
        sample_rate=SAMPLE_RATE,
        timeout_s=max(1, int(math.ceil(timeout_s))),
    )
    master_lufs = None if norm_result.after.is_silent else round(norm_result.after.input_i, 2)
    master_peak = None if norm_result.after.is_silent else round(norm_result.after.input_tp, 2)
    report = AudioQCReport(
        voice_model=voice_model,
        voice_id=voice_id,
        voice_is_stock_synthetic=voice_is_stock,
        single_model_consistent=single_model_consistent,
        scenes=list(scene_qcs),
        act_music_beds=act_beds,
        sfx_cues=sfx_cues,
        sidechain_ducked=include_music,
        apad_applied=True,
        master_lufs=master_lufs,
        master_peak_dbtp=master_peak,
        target_master_lufs=MASTER_TARGET_LUFS,
        target_master_dbtp=MASTER_TARGET_DBTP,
    )
    return out_master_wav, report
