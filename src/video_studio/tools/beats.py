"""Audio beat, onset, and structural section analysis tool (`beat-analyze`) built on librosa (ISC).

Reclassifies beat detection from a standalone motion renderer into a pure analysis tool under
`video_studio.tools` so downstream timelines and renders consume beat cuts through the canonical
`render.py` / `timeline.py` pipeline without duplicating FFmpeg or caption renderers.
"""

from __future__ import annotations

import importlib.util
import json
import math
import subprocess
import tempfile
from pathlib import Path
from typing import Any, ClassVar

import numpy as np

from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.render import RenderError
from video_studio.render import _ffmpeg as render_ffmpeg
from video_studio.render import probe as render_probe
from video_studio.tools.base import Tool, ToolInputError, ToolOutput

DEFAULT_SR = 22050
DEFAULT_HOP_LENGTH = 512
DEFAULT_MAX_ONSET_POINTS = 300
DEFAULT_FPS = 30.0
DECODE_TIMEOUT_S = 120.0


def _decode_to_wav(
    audio_path: Path, wav_path: Path, *, sr: int = DEFAULT_SR, timeout_s: float = DECODE_TIMEOUT_S
) -> None:
    """Decode any local audio/video container to mono 16-bit PCM WAV using `render._ffmpeg` + `run_bounded`."""
    try:
        exe = render_ffmpeg()
    except RenderError as exc:
        raise RuntimeError(str(exc)) from exc

    cmd = [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-i",
        str(audio_path),
        "-vn",
        "-sn",
        "-dn",
        "-ac",
        "1",
        "-ar",
        str(sr),
        "-c:a",
        "pcm_s16le",
        str(wav_path),
    ]
    try:
        proc = run_bounded(cmd, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg timed out decoding {audio_path.name} after {timeout_s:g}s") from exc
    except OutputLimitExceeded as exc:
        raise RuntimeError(f"ffmpeg output exceeded limit decoding {audio_path.name}: {exc}") from exc
    except OSError as exc:
        raise RuntimeError(f"ffmpeg could not be started: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip()[-500:]
        raise RuntimeError(f"ffmpeg could not decode audio {audio_path.name}: {tail}")


def _detect_sections(librosa: Any, y: np.ndarray, sr: int, hop_length: int, duration_s: float) -> list[dict[str, Any]]:
    """Estimate structural audio sections using librosa agglomerative clustering on MFCCs."""
    rms = librosa.feature.rms(y=y, hop_length=hop_length)[0]
    rms_peak = float(np.max(rms)) if rms.size else 0.0
    norm_rms = (rms / rms_peak) if rms_peak > 0.0 else np.zeros_like(rms)
    rms_times = librosa.frames_to_time(np.arange(norm_rms.size), sr=sr, hop_length=hop_length)

    bound_times = [0.0, duration_s]
    if duration_s >= 3.0 and rms.size >= 16 and rms_peak > 0.0:
        mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=12, hop_length=hop_length)
        target_k = max(2, min(8, int(round(duration_s / 6.0)) or 2))
        k = min(target_k, max(1, mfcc.shape[1] // 8))
        if k >= 2:
            try:
                bounds = librosa.segment.agglomerative(mfcc, k)
                raw = librosa.frames_to_time(bounds, sr=sr, hop_length=hop_length)
                pts = [0.0]
                for t in sorted(float(x) for x in raw):
                    if t - pts[-1] >= 0.5 and duration_s - t >= 0.5:
                        pts.append(round(t, 4))
                pts.append(duration_s)
                bound_times = pts
            except Exception:
                bound_times = [0.0, duration_s]

    sections: list[dict[str, Any]] = []
    for idx, (start_s, end_s) in enumerate(zip(bound_times[:-1], bound_times[1:], strict=True)):
        mask = (rms_times >= start_s) & (rms_times <= end_s)
        mean_energy = round(float(np.mean(norm_rms[mask])) if np.any(mask) else 0.0, 4)
        sections.append(
            {
                "index": idx,
                "start_s": round(start_s, 4),
                "end_s": round(end_s, 4),
                "duration_s": round(max(0.0, end_s - start_s), 4),
                "mean_energy": mean_energy,
            }
        )
    return sections


def analyze_audio(
    audio_path: Path | str,
    *,
    sr: int = DEFAULT_SR,
    hop_length: int = DEFAULT_HOP_LENGTH,
    max_onset_points: int = DEFAULT_MAX_ONSET_POINTS,
) -> dict[str, Any]:
    """Analyze an audio or video file with librosa and return tempo, beat times, onset strength, and sections."""
    path = Path(audio_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"audio file not found: {path}")
    if importlib.util.find_spec("librosa") is None:
        raise RuntimeError("librosa is not installed; install with: uv sync --extra beats")

    import librosa

    with tempfile.TemporaryDirectory(prefix="vs-beats-analyze-") as tmpdir:
        wav_path = Path(tmpdir) / "mono.wav"
        _decode_to_wav(path, wav_path, sr=sr)
        y, loaded_sr = librosa.load(str(wav_path), sr=sr, mono=True)

    duration_s = round(float(librosa.get_duration(y=y, sr=loaded_sr)), 4)
    if y.size == 0 or duration_s <= 0.0:
        return {
            "duration_s": 0.0,
            "sample_rate": int(loaded_sr),
            "tempo_bpm": 0.0,
            "beat_count": 0,
            "beat_times": [],
            "onset_strength": {"mean": 0.0, "max": 0.0, "per_beat": [], "times": [], "values": []},
            "sections": [],
        }

    onset_env = librosa.onset.onset_strength(y=y, sr=loaded_sr, hop_length=hop_length)
    peak = float(np.max(onset_env)) if onset_env.size else 0.0
    norm_env = (onset_env / peak) if peak > 0.0 else np.zeros_like(onset_env)

    if peak > 0.0:
        tempo_raw, beat_frames = librosa.beat.beat_track(
            onset_envelope=onset_env,
            sr=loaded_sr,
            hop_length=hop_length,
        )
        tempo_arr = np.asarray(tempo_raw, dtype=float).reshape(-1)
        tempo_bpm = round(float(tempo_arr[0]) if tempo_arr.size else 0.0, 2)
        raw_times = librosa.frames_to_time(beat_frames, sr=loaded_sr, hop_length=hop_length)
        beat_times: list[float] = []
        per_beat: list[float] = []
        for frame_idx, t in zip(beat_frames, raw_times, strict=False):
            t_val = round(float(t), 4)
            if 0.0 <= t_val <= duration_s:
                beat_times.append(t_val)
                idx = int(frame_idx)
                strength = float(norm_env[idx]) if 0 <= idx < norm_env.size else 0.0
                per_beat.append(round(strength, 4))
    else:
        tempo_bpm = 0.0
        beat_times = []
        per_beat = []

    env_times = librosa.frames_to_time(np.arange(norm_env.size), sr=loaded_sr, hop_length=hop_length)
    if norm_env.size > max_onset_points and max_onset_points > 0:
        indices = np.linspace(0, norm_env.size - 1, max_onset_points, dtype=int)
        curve_times = [round(float(env_times[i]), 4) for i in indices]
        curve_values = [round(float(norm_env[i]), 4) for i in indices]
    else:
        curve_times = [round(float(t), 4) for t in env_times]
        curve_values = [round(float(v), 4) for v in norm_env]

    sections = _detect_sections(librosa, y, loaded_sr, hop_length, duration_s)

    return {
        "duration_s": duration_s,
        "sample_rate": int(loaded_sr),
        "tempo_bpm": tempo_bpm,
        "beat_count": len(beat_times),
        "beat_times": beat_times,
        "onset_strength": {
            "mean": round(float(np.mean(norm_env)) if norm_env.size else 0.0, 4),
            "max": round(float(np.max(norm_env)) if norm_env.size else 0.0, 4),
            "per_beat": per_beat,
            "times": curve_times,
            "values": curve_values,
        },
        "sections": sections,
    }


def compute_beat_cuts(
    beat_times: list[float],
    duration_s: float,
    *,
    cut_every_n_beats: int = 1,
    start_beat: int = 0,
    fps: float = DEFAULT_FPS,
) -> list[tuple[int, int]]:
    """Compute contiguous `(start_frame, end_frame)` cut segments anchored to detected beats."""
    total_frames = max(1, round(duration_s * fps))
    selected = beat_times[start_beat::cut_every_n_beats]
    min_frames = max(2, round(0.08 * fps))

    boundaries = [0]
    for t in selected:
        frame = round(t * fps)
        if frame - boundaries[-1] >= min_frames and total_frames - frame >= min_frames:
            boundaries.append(frame)
    boundaries.append(total_frames)
    return list(zip(boundaries[:-1], boundaries[1:], strict=True))


def _check_has_audio(path: Path) -> None:
    try:
        info = render_probe(path)
    except (RenderError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ToolInputError([{"path": "inputs.audio", "message": f"cannot read media metadata: {exc}"}]) from exc
    streams = info.get("streams") or []
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise ToolInputError([{"path": "inputs.audio", "message": f"{path.name} has no audio stream"}])


class BeatAnalyzeTool(Tool):
    """Analyze tempo, beat timestamps, onset strength, structural sections, and beat-aligned cut boundaries."""

    name: ClassVar[str] = "beat-analyze"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Detect tempo (BPM), beat times, onset strength, sections, and frame-aligned beat cuts using librosa."
    )
    inputs: ClassVar[dict[str, str]] = {"audio": "audio/*,video/*"}
    license: ClassVar[str] = "ISC (librosa)"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "sr": {
                "type": "integer",
                "minimum": 8000,
                "maximum": 48000,
                "default": DEFAULT_SR,
                "description": "Analysis sample rate in Hz (default 22050).",
            },
            "hop_length": {
                "type": "integer",
                "minimum": 64,
                "maximum": 4096,
                "default": DEFAULT_HOP_LENGTH,
                "description": "STFT hop size in samples (default 512).",
            },
            "max_onset_points": {
                "type": "integer",
                "minimum": 10,
                "maximum": 2000,
                "default": DEFAULT_MAX_ONSET_POINTS,
                "description": "Maximum downsampled onset envelope points included in the JSON report.",
            },
            "cut_every_n_beats": {
                "type": "integer",
                "minimum": 1,
                "maximum": 32,
                "default": 1,
                "description": "Emit one cut segment per N beats.",
            },
            "start_beat": {
                "type": "integer",
                "minimum": 0,
                "maximum": 1000,
                "default": 0,
                "description": "Zero-based index of the first beat to anchor cuts on.",
            },
            "fps": {
                "type": "number",
                "minimum": 1.0,
                "maximum": 120.0,
                "default": DEFAULT_FPS,
                "description": "Target frame rate used to compute frame-aligned beat cut boundaries.",
            },
        },
    }

    def available(self) -> tuple[bool, str]:
        try:
            render_ffmpeg()
        except RenderError as exc:
            return False, str(exc)
        if importlib.util.find_spec("librosa") is None:
            return False, "librosa is not installed; install with: uv sync --extra beats"
        return True, ""

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if not isinstance(inputs, dict):
            raise ToolInputError([{"path": "inputs", "message": "inputs must be a mapping"}])
        raw_audio = inputs.get("audio")
        audio_path: Path | None = None
        if raw_audio is None:
            errors.append({"path": "inputs.audio", "message": "missing required input 'audio'"})
        else:
            audio_path = Path(raw_audio)
            if not audio_path.is_file():
                errors.append({"path": "inputs.audio", "message": f"file not found: {audio_path}"})
            elif audio_path.stat().st_size == 0:
                errors.append({"path": "inputs.audio", "message": f"file is empty: {audio_path.name}"})

        if not isinstance(params, dict):
            errors.append({"path": "params", "message": "params must be a JSON object"})
        else:
            props = self.params_schema["properties"]
            for key in sorted(set(params) - set(props)):
                errors.append({"path": f"params.{key}", "message": f"unknown parameter '{key}'"})
            for key, spec in props.items():
                if key not in params or params[key] is None:
                    continue
                val = params[key]
                expected = spec["type"]
                if expected == "integer":
                    if isinstance(val, bool) or not isinstance(val, int):
                        errors.append({"path": f"params.{key}", "message": "must be an integer"})
                        continue
                elif expected == "number":
                    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                        errors.append({"path": f"params.{key}", "message": "must be a finite number"})
                        continue
                if "minimum" in spec and val < spec["minimum"]:
                    errors.append({"path": f"params.{key}", "message": f"must be >= {spec['minimum']}"})
                if "maximum" in spec and val > spec["maximum"]:
                    errors.append({"path": f"params.{key}", "message": f"must be <= {spec['maximum']}"})

        if errors:
            raise ToolInputError(errors)
        assert audio_path is not None
        _check_has_audio(audio_path)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        audio_path = Path(inputs["audio"])
        sr = int(params.get("sr", DEFAULT_SR))
        hop_length = int(params.get("hop_length", DEFAULT_HOP_LENGTH))
        max_onset_points = int(params.get("max_onset_points", DEFAULT_MAX_ONSET_POINTS))
        cut_every_n_beats = int(params.get("cut_every_n_beats", 1))
        start_beat = int(params.get("start_beat", 0))
        fps = float(params.get("fps", DEFAULT_FPS))

        analysis = analyze_audio(
            audio_path,
            sr=sr,
            hop_length=hop_length,
            max_onset_points=max_onset_points,
        )
        raw_cuts = compute_beat_cuts(
            analysis["beat_times"],
            analysis["duration_s"],
            cut_every_n_beats=cut_every_n_beats,
            start_beat=start_beat,
            fps=fps,
        )
        beat_cuts = [
            {
                "index": idx,
                "start_frame": start_f,
                "end_frame": end_f,
                "start_s": round(start_f / fps, 4),
                "end_s": round(end_f / fps, 4),
                "duration_s": round((end_f - start_f) / fps, 4),
            }
            for idx, (start_f, end_f) in enumerate(raw_cuts)
        ]

        report: dict[str, Any] = {
            "tool": self.name,
            "license": self.license,
            "fps": fps,
            "cut_every_n_beats": cut_every_n_beats,
            "start_beat": start_beat,
            **analysis,
            "beat_cuts": beat_cuts,
        }
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        report_path = out_dir / "beats.json"
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

        return ToolOutput(
            files=[report_path],
            data={
                "tool": self.name,
                "license": self.license,
                "duration_s": analysis["duration_s"],
                "sample_rate": analysis["sample_rate"],
                "tempo_bpm": analysis["tempo_bpm"],
                "beat_count": analysis["beat_count"],
                "beat_times": analysis["beat_times"],
                "section_count": len(analysis["sections"]),
                "cut_count": len(beat_cuts),
                "beat_cuts": beat_cuts,
                "report_file": report_path.name,
            },
        )
