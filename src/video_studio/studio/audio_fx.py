"""Local audio clean-up and phrase splicing with ffmpeg (no network, no paid APIs)."""

from __future__ import annotations

import json
import math
import re
import subprocess
import tempfile
from array import array
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"
PROBE_TIMEOUT_S = 60
CONTEXT_MS = 2000
MAX_MATCH_GAIN_DB = 18.0
# Below this integrated loudness a clip is treated as silence and not used to derive a gain.
SILENCE_LUFS = -60.0

_AUDIO_CODECS = {
    ".wav": ["-c:a", "pcm_s16le"],
    ".flac": ["-c:a", "flac"],
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    ".m4a": ["-c:a", "aac", "-b:a", "192k"],
    ".aac": ["-c:a", "aac", "-b:a", "192k"],
    ".mp4": ["-c:a", "aac", "-b:a", "192k"],
    ".mov": ["-c:a", "aac", "-b:a", "192k"],
    ".mkv": ["-c:a", "aac", "-b:a", "192k"],
}


class AudioFxError(ValueError):
    """An audio operation failed or was given unusable input."""


@dataclass(frozen=True)
class Loudness:
    integrated_lufs: float
    true_peak_db: float
    lra: float


@dataclass(frozen=True)
class CleanupReport:
    before: Loudness
    after: Loudness
    filters: list[str]


@dataclass(frozen=True)
class SpliceReport:
    new_duration_ms: int
    delta_ms: int
    replacement_ms: int


def _run(cmd: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AudioFxError(f"{cmd[0]} timed out after {timeout:g}s") from exc
    except FileNotFoundError as exc:
        raise AudioFxError(f"{cmd[0]} is not installed") from exc
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-6:])
        raise AudioFxError(f"{cmd[0]} failed ({proc.returncode}): {tail}")
    return proc


def _ffmpeg(args: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return _run([FFMPEG, "-hide_banner", "-nostats", "-y", *args], timeout)


def _require_file(path: Path, what: str = "input") -> None:
    if not Path(path).is_file():
        raise AudioFxError(f"{what} file not found: {path}")


def _streams(path: Path) -> list[dict]:
    proc = _run([FFPROBE, "-v", "error", "-print_format", "json", "-show_streams", str(path)], PROBE_TIMEOUT_S)
    try:
        return json.loads(proc.stdout).get("streams", [])
    except json.JSONDecodeError as exc:
        raise AudioFxError(f"cannot read media info: {path}") from exc


def _audio_stream(path: Path, what: str = "input") -> dict:
    stream = next((s for s in _streams(path) if s.get("codec_type") == "audio"), None)
    if stream is None:
        raise AudioFxError(f"{what} has no audio stream: {path}")
    return stream


def duration_ms(path: Path) -> int:
    """Container duration in whole milliseconds."""
    _require_file(path)
    proc = _run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        PROBE_TIMEOUT_S,
    )
    try:
        return round(float(proc.stdout.strip()) * 1000)
    except ValueError as exc:
        raise AudioFxError(f"cannot read duration: {path}") from exc


def _loudnorm_json(path: Path, prefilter: str, timeout: float) -> dict[str, float]:
    chain = f"{prefilter}," if prefilter else ""
    proc = _ffmpeg(
        ["-i", str(path), "-vn", "-af", f"{chain}loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        timeout,
    )
    blocks = re.findall(r"\{[^{}]*\}", proc.stderr)
    for block in reversed(blocks):
        if "input_i" in block:
            try:
                raw = json.loads(block)
            except json.JSONDecodeError as exc:
                raise AudioFxError(f"cannot parse loudness report for {path}") from exc
            return {k: float(v) for k, v in raw.items() if re.fullmatch(r"-?(inf|\d+(\.\d+)?)", str(v))}
    raise AudioFxError(f"no loudness report from ffmpeg for {path}")


def _loudness_from(raw: dict[str, float]) -> Loudness:
    return Loudness(raw["input_i"], raw["input_tp"], raw["input_lra"])


def measure_loudness(path: Path, timeout: float = 300) -> Loudness:
    """EBU R128 integrated loudness, true peak and loudness range of the first audio stream."""
    _require_file(path)
    _audio_stream(path)
    return _loudness_from(_loudnorm_json(path, "", timeout))


def cleanup_audio(
    src: Path,
    dst: Path,
    *,
    denoise: bool = True,
    eq: bool = True,
    target_lufs: float = -16.0,
    true_peak_db: float = -1.5,
    timeout: float = 600,
) -> CleanupReport:
    """High-pass, optional denoise and speech EQ, then two-pass linear loudness normalisation."""
    _require_file(src)
    stream = _audio_stream(src)
    if not -70 <= target_lufs <= -5:
        raise AudioFxError("target_lufs must be between -70 and -5")
    if not -9 <= true_peak_db <= 0:
        raise AudioFxError("true_peak_db must be between -9 and 0")
    codec = _AUDIO_CODECS.get(dst.suffix.lower())
    if codec is None:
        raise AudioFxError(f"unsupported output format: {dst.suffix or dst.name}")

    filters = ["highpass=f=80"]
    if denoise:
        filters.append("afftdn=nr=12:nf=-30")
    if eq:
        filters += ["equalizer=f=250:t=q:w=1:g=-2", "equalizer=f=3000:t=q:w=1:g=2"]
    pre = ",".join(filters)
    before = _loudness_from(_loudnorm_json(src, "", timeout))
    stats = _loudnorm_json(src, pre, timeout)
    if not math.isfinite(stats["input_i"]):
        raise AudioFxError("audio is silent; nothing to normalise")

    norm = (
        f"loudnorm=I={target_lufs:g}:TP={true_peak_db:g}:LRA=11"
        f":measured_I={stats['input_i']}:measured_TP={stats['input_tp']}:measured_LRA={stats['input_lra']}"
        f":measured_thresh={stats['input_thresh']}:offset={stats['target_offset']}:linear=true"
    )
    rate = stream.get("sample_rate")
    chain = [*filters, norm] + ([f"aresample={rate}"] if rate else [])
    has_video = any(s.get("codec_type") == "video" for s in _streams(src))
    video = ["-map", "0:v", "-c:v", "copy"] if has_video else ["-vn"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    _ffmpeg(["-i", str(src), *video, "-map", "0:a:0", "-af", ",".join(chain), *codec, str(dst)], timeout)
    return CleanupReport(before=before, after=measure_loudness(dst, timeout), filters=[*filters, "loudnorm"])


def _escape_filter_path(path: Path) -> str:
    """Escape a filesystem path for use inside an FFmpeg filter option value."""
    text = str(path)
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")


def denoise_audio(
    src: Path,
    dst: Path,
    *,
    engine: str = "afftdn",
    strength: float = 0.85,
    model_path: Path | None = None,
    speech_eq: bool = False,
    normalize: bool = False,
    target_lufs: float = -16.0,
    true_peak_db: float = -1.5,
    timeout: float = 600,
) -> list[str]:
    """Canonical denoise + optional speech EQ + optional two-pass EBU R128 loudness normalization.

    Reconciles VS-08-010 and `tools/enhance.py` onto a single FFmpeg filter chain (`afftdn` or RNNoise `arnndn`)
    plus `cleanup_audio()` for two-pass loudness normalization.
    """
    _require_file(src)
    stream = _audio_stream(src)
    if not 0.0 <= strength <= 1.0:
        raise AudioFxError("strength must be between 0.0 and 1.0")
    suffix = dst.suffix.lower()
    codec = _AUDIO_CODECS.get(suffix)
    if codec is None:
        raise AudioFxError(f"unsupported output format: {dst.suffix or dst.name}")

    if engine == "afftdn" and normalize:
        report = cleanup_audio(
            src,
            dst,
            denoise=strength > 0.0,
            eq=speech_eq,
            target_lufs=target_lufs,
            true_peak_db=true_peak_db,
            timeout=timeout,
        )
        return report.filters

    filters: list[str] = []
    if speech_eq:
        filters.append("highpass=f=80")

    if engine == "arnndn":
        if model_path is None or not Path(model_path).is_file():
            raise AudioFxError(f"RNNoise model file not found: {model_path}")
        escaped = _escape_filter_path(Path(model_path))
        filters.append(f"aresample=48000,arnndn=m='{escaped}':mix={strength:.4g}")
    elif engine == "afftdn":
        if strength > 0.0:
            nr_db = round(2.0 + 28.0 * strength, 2)
            filters.append(f"afftdn=nr={nr_db:g}:nf=-30")
        else:
            filters.append("anull")
    else:
        raise AudioFxError(f"unsupported denoise engine: {engine!r}")

    if speech_eq:
        filters += ["equalizer=f=250:t=q:w=1:g=-2", "equalizer=f=3000:t=q:w=1:g=2"]

    rate = stream.get("sample_rate")
    if rate:
        filters.append(f"aresample={rate}")

    has_video = any(s.get("codec_type") == "video" for s in _streams(src))
    video = ["-map", "0:v", "-c:v", "copy"] if has_video else ["-vn"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    if normalize:
        with tempfile.TemporaryDirectory(prefix="audiofx-denoise-") as tmpname:
            staged = Path(tmpname) / f"staged{suffix}"
            _ffmpeg(["-i", str(src), *video, "-map", "0:a:0", "-af", ",".join(filters), *codec, str(staged)], timeout)
            cleanup_audio(
                staged,
                dst,
                denoise=False,
                eq=False,
                target_lufs=target_lufs,
                true_peak_db=true_peak_db,
                timeout=timeout,
            )
        return [*filters, "loudnorm"]

    _ffmpeg(["-i", str(src), *video, "-map", "0:a:0", "-af", ",".join(filters), *codec, str(dst)], timeout)
    return filters


def shift_after(
    words: Sequence[tuple[str, int, int]], start_ms: int, end_ms: int, delta_ms: int
) -> list[tuple[str, int, int]]:
    """Re-time (text, start_ms, end_ms) words after a splice of [start_ms, end_ms).

    Words overlapping the replaced range are dropped, words before it are kept, words after it move by delta_ms.
    """
    out: list[tuple[str, int, int]] = []
    for text, w_start, w_end in words:
        if w_end <= start_ms:
            out.append((text, w_start, w_end))
        elif w_start >= end_ms:
            out.append((text, w_start + delta_ms, w_end + delta_ms))
    return out


def _layout(stream: dict) -> str:
    layout = stream.get("channel_layout")
    if layout and layout != "unknown":
        return layout
    return {1: "mono", 2: "stereo"}.get(int(stream.get("channels", 2)), "stereo")


def _context_loudness(src: Path, start_ms: int, end_ms: int, total_ms: int, tmp: Path, timeout: float) -> float | None:
    parts: list[str] = []
    if start_ms > 0:
        a = max(0, start_ms - CONTEXT_MS) / 1000
        parts.append(f"[0:a]atrim=start={a}:end={start_ms / 1000},asetpts=PTS-STARTPTS[c{len(parts)}]")
    if end_ms < total_ms:
        b = min(total_ms, end_ms + CONTEXT_MS) / 1000
        parts.append(f"[0:a]atrim=start={end_ms / 1000}:end={b},asetpts=PTS-STARTPTS[c{len(parts)}]")
    if not parts:
        return None
    labels = "".join(f"[c{i}]" for i in range(len(parts)))
    graph = ";".join([*parts, f"{labels}concat=n={len(parts)}:v=0:a=1[o]"])
    out = tmp / "context.wav"
    _ffmpeg(["-i", str(src), "-filter_complex", graph, "-map", "[o]", "-c:a", "pcm_f32le", str(out)], timeout)
    value = _loudnorm_json(out, "", timeout)["input_i"]
    return value if math.isfinite(value) and value > SILENCE_LUFS else None


def _f32_samples(path: Path) -> array[float]:
    samples = array("f")
    samples.frombytes(path.read_bytes())
    return samples


def _crossfade_into(rep_samples: array[float], edge_samples: array[float], channels: int, *, at_head: bool) -> None:
    """Apply an equal-power quarter-sine (`qsin`) crossfade in place on `rep_samples`."""
    frames = min(len(rep_samples), len(edge_samples)) // channels
    if frames <= 0:
        return
    rep_offset = 0 if at_head else len(rep_samples) - frames * channels
    edge_offset = 0 if at_head else len(edge_samples) - frames * channels
    for k in range(frames):
        theta = 0.5 * math.pi * (k + 1) / (frames + 1)
        w_edge = math.cos(theta) if at_head else math.sin(theta)
        w_rep = math.sin(theta) if at_head else math.cos(theta)
        r_base = rep_offset + k * channels
        e_base = edge_offset + k * channels
        for ch in range(channels):
            rep_samples[r_base + ch] = edge_samples[e_base + ch] * w_edge + rep_samples[r_base + ch] * w_rep


def splice_phrase(
    src: Path,
    dst: Path,
    *,
    start_ms: int,
    end_ms: int,
    replacement: Path,
    crossfade_ms: int = 25,
    match_loudness: bool = True,
    timeout: float = 300,
) -> SpliceReport:
    """Replace src audio in [start_ms, end_ms) with another audio file, crossfading both joins.

    Output is audio only. New duration = start_ms + replacement length + (src length - end_ms).
    """
    _require_file(src)
    _require_file(replacement, "replacement")
    if start_ms < 0 or start_ms >= end_ms:
        raise AudioFxError("start_ms must be >= 0 and less than end_ms")
    if crossfade_ms < 0:
        raise AudioFxError("crossfade_ms must be >= 0")
    codec = _AUDIO_CODECS.get(dst.suffix.lower())
    if codec is None:
        raise AudioFxError(f"unsupported output format: {dst.suffix or dst.name}")
    stream = _audio_stream(src)
    _audio_stream(replacement, "replacement")
    total_ms = duration_ms(src)
    if end_ms > total_ms:
        raise AudioFxError(f"end_ms {end_ms} is past the end of the audio ({total_ms} ms)")
    rate = int(stream.get("sample_rate") or 48000)
    layout = _layout(stream)
    channels = 1 if layout == "mono" else 2 if layout == "stereo" else max(1, int(stream.get("channels") or 2))
    fmt = f"aresample={rate},aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts={layout}"
    trim = "silenceremove=start_periods=1:start_threshold=-50dB:detection=peak"

    with tempfile.TemporaryDirectory(prefix="audiofx-") as tmpname:
        tmp = Path(tmpname)
        rep = tmp / "replacement.wav"
        _ffmpeg(
            [
                "-i",
                str(replacement),
                "-vn",
                "-af",
                f"{fmt},{trim},areverse,{trim},areverse",
                "-c:a",
                "pcm_f32le",
                str(rep),
            ],
            timeout,
        )
        rep_ms = duration_ms(rep)
        if rep_ms < 20:
            raise AudioFxError("replacement is silent or too short")

        gain_db = 0.0
        if match_loudness:
            target = _context_loudness(src, start_ms, end_ms, total_ms, tmp, timeout)
            have = _loudnorm_json(rep, "", timeout)["input_i"]
            if target is not None and math.isfinite(have) and have > SILENCE_LUFS:
                gain_db = max(-MAX_MATCH_GAIN_DB, min(MAX_MATCH_GAIN_DB, target - have))

        # Crossfade the short join windows directly into the replacement PCM, then join sequentially via `concat`.
        # FFmpeg 7.1's `acrossfade` races under multithreaded demuxing when the replacement hits EOF before input 0.
        cf = min(crossfade_ms, rep_ms // 3)
        head_d = min(cf, total_ms - start_ms) if start_ms > 0 else 0
        tail_d = min(cf, end_ms) if end_ms < total_ms else 0

        rep_f32 = tmp / "rep.f32"
        _ffmpeg(["-i", str(rep), "-vn", "-af", f"volume={gain_db:.3f}dB", "-f", "f32le", str(rep_f32)], timeout)
        rep_samples = _f32_samples(rep_f32)
        if head_d > 0:
            head_edge = tmp / "head_edge.f32"
            _ffmpeg(
                [
                    "-i",
                    str(src),
                    "-vn",
                    "-af",
                    f"{fmt},atrim=start={start_ms / 1000}:end={(start_ms + head_d) / 1000},asetpts=PTS-STARTPTS",
                    "-f",
                    "f32le",
                    str(head_edge),
                ],
                timeout,
            )
            _crossfade_into(rep_samples, _f32_samples(head_edge), channels, at_head=True)
        if tail_d > 0:
            tail_edge = tmp / "tail_edge.f32"
            _ffmpeg(
                [
                    "-i",
                    str(src),
                    "-vn",
                    "-af",
                    f"{fmt},atrim=start={(end_ms - tail_d) / 1000}:end={end_ms / 1000},asetpts=PTS-STARTPTS",
                    "-f",
                    "f32le",
                    str(tail_edge),
                ],
                timeout,
            )
            _crossfade_into(rep_samples, _f32_samples(tail_edge), channels, at_head=False)
        mid = tmp / "mid.wav"
        rep_f32.write_bytes(rep_samples.tobytes())
        _ffmpeg(
            [
                "-f",
                "f32le",
                "-ar",
                str(rate),
                "-ch_layout",
                layout,
                "-i",
                str(rep_f32),
                "-c:a",
                "pcm_f32le",
                str(mid),
            ],
            timeout,
        )

        graph: list[str] = []
        pieces: list[str] = []
        if start_ms > 0:
            graph.append(f"[0:a]{fmt},atrim=start=0:end={start_ms / 1000},asetpts=PTS-STARTPTS[head]")
            pieces.append("[head]")
        graph.append(f"[1:a]{fmt},asetpts=PTS-STARTPTS[rep]")
        pieces.append("[rep]")
        if end_ms < total_ms:
            graph.append(f"[0:a]{fmt},atrim=start={end_ms / 1000},asetpts=PTS-STARTPTS[tail]")
            pieces.append("[tail]")
        if len(pieces) == 1:
            graph[-1] = f"[1:a]{fmt},asetpts=PTS-STARTPTS[out]"
        else:
            graph.append(f"{''.join(pieces)}concat=n={len(pieces)}:v=0:a=1[out]")
        dst.parent.mkdir(parents=True, exist_ok=True)
        _ffmpeg(
            ["-i", str(src), "-i", str(mid), "-filter_complex", ";".join(graph), "-map", "[out]", *codec, str(dst)],
            timeout,
        )

    new_ms = duration_ms(dst)
    return SpliceReport(new_duration_ms=new_ms, delta_ms=rep_ms - (end_ms - start_ms), replacement_ms=rep_ms)
