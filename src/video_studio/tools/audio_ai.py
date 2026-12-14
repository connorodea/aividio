"""Audio AI and synthesis media tools sharing the common `video_studio.tools.base.Tool` contract.

Tools in this module:
- `stem-split`: 4-stem or 2-stem source separation using Demucs v4 (MIT).
- `vocal-remove`: 2-stem vocal removal convenience wrapper around Demucs v4 (MIT).
- `transcribe`: word-level transcription to JSON/SRT/VTT/TXT wrapping Deepgram Nova-3 and `WhisperAligner`.
- `tts`: text-to-speech wrapping Video Studio's existing providers (Deepgram, Fish Audio, Kokoro, eSpeak NG).
- `voice-convert`: voice conversion using OpenVoice v2 (MIT) with mandatory consent attestation and AI disclosure.
- `sfx-generate`: deterministic offline procedural SFX synthesizer (8 presets) plus optional paid commercial fal.ai SFX.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import wave
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from typing import Any, ClassVar

import httpx

from video_studio import edit_ops as eo
from video_studio import film_sfx
from video_studio.align import WhisperAligner
from video_studio.audio import wav_duration_ms
from video_studio.config import Settings
from video_studio.diarize import supported_wav_labels
from video_studio.film_sfx import SFX_DEFAULT_DURATION_S, SFX_DEFAULT_PITCH_HZ, SFX_PRESETS
from video_studio.proc import OutputLimitExceeded, run_bounded
from video_studio.providers.base import ProviderError, TTSProvider
from video_studio.providers.fal import FalClient
from video_studio.providers.kokoro_proc import KokoroProcessTTS
from video_studio.providers.replicate import ReplicateClient
from video_studio.providers.replicate_whisper import (
    DEFAULT_REPLICATE_WHISPER_MODEL,
    ReplicateWhisperAligner,
)
from video_studio.render import RenderError, _ffmpeg
from video_studio.render import probe as render_probe
from video_studio.studio import transcript as studio_transcript
from video_studio.tools.base import Tool, ToolInputError, ToolOutput
from video_studio.voiceover import asr_available
from video_studio.voices import language_for as kokoro_language_for

MAX_AUDIO_INPUT_BYTES = 50 * 1024 * 1024
MAX_AUDIO_DOWNLOAD_BYTES = 100 * 1024 * 1024
DEEPGRAM_LISTEN_URL = "https://api.deepgram.com/v1/listen"
DEEPGRAM_STT_DEFAULT_MODEL = "nova-3"

DEFAULT_DEMUCS_REPLICATE_MODEL = "cjwbw/demucs:25a173108cff36ef9f80f854c162d01df9e6528be175794b81158fa03836d953"
DEFAULT_DEMUCS_FAL_MODEL = "fal-ai/demucs"

DEFAULT_OPENVOICE_REPLICATE_MODEL = "chenxwh/openvoice"
DEFAULT_OPENVOICE_FAL_MODEL = "fal-ai/openvoice-v2"

DEFAULT_SFX_FAL_MODEL = "fal-ai/elevenlabs/sound-effects/v2"

DEMUCS_MODELS = ("htdemucs", "htdemucs_ft", "mdx_extra")
STEMS_4 = ("vocals", "drums", "bass", "other")
STEMS_2 = ("vocals", "no_vocals")
STEM_OUTPUT_FORMATS = ("wav", "mp3", "flac")
SPEECH_OUTPUT_FORMATS = ("wav", "mp3", "m4a")
TRANSCRIBE_FORMATS = ("json", "srt", "vtt", "txt")
LANG_PATTERN = re.compile(r"^[a-z]{2,3}$")
VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"})

_MIME_BY_SUFFIX: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".webm": "video/webm",
}

_FFMPEG_AUDIO_CODECS: dict[str, list[str]] = {
    "wav": ["-c:a", "pcm_s16le"],
    "flac": ["-c:a", "flac"],
    "mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    "m4a": ["-c:a", "aac", "-b:a", "192k"],
}


# ---------------------------------------------------------------------------
# Shared validation & media helpers
# ---------------------------------------------------------------------------


def _load_settings(settings: Settings | None) -> Settings:
    return settings if settings is not None else Settings()


def _check_unknown_params(params: dict[str, Any], schema: dict[str, Any], errors: list[dict[str, str]]) -> None:
    if schema.get("additionalProperties") is False:
        allowed = set(schema.get("properties", {}).keys())
        for key in sorted(params.keys()):
            if key not in allowed:
                errors.append({"path": f"params.{key}", "message": f"unknown parameter {key!r}"})


def _require_input_file(inputs: dict[str, Path], key: str, errors: list[dict[str, str]]) -> Path | None:
    raw = inputs.get(key)
    if raw is None:
        errors.append({"path": f"inputs.{key}", "message": f"missing required input {key!r}"})
        return None
    path = Path(raw)
    if not path.is_file():
        errors.append({"path": f"inputs.{key}", "message": f"file does not exist: {path}"})
        return None
    if path.stat().st_size == 0:
        errors.append({"path": f"inputs.{key}", "message": f"file is empty: {path}"})
        return None
    return path


def _validate_enum(
    params: dict[str, Any], key: str, choices: tuple[str, ...] | tuple[int, ...], errors: list[dict[str, str]]
) -> None:
    if key not in params or params[key] is None:
        return
    val = params[key]
    if isinstance(val, bool) or val not in choices:
        errors.append({"path": f"params.{key}", "message": f"must be one of {list(choices)}"})


def _validate_bool(params: dict[str, Any], key: str, errors: list[dict[str, str]]) -> None:
    if key in params and not isinstance(params[key], bool):
        errors.append({"path": f"params.{key}", "message": "must be a boolean"})


def _validate_number(
    params: dict[str, Any],
    key: str,
    lo: float,
    hi: float,
    errors: list[dict[str, str]],
    *,
    integer: bool = False,
) -> None:
    if key not in params or params[key] is None:
        return
    val = params[key]
    if isinstance(val, bool) or (integer and not isinstance(val, int)) or not isinstance(val, int | float):
        kind = "an integer" if integer else "a number"
        errors.append({"path": f"params.{key}", "message": f"must be {kind}"})
        return
    if not math.isfinite(float(val)) or not (lo <= float(val) <= hi):
        errors.append({"path": f"params.{key}", "message": f"must be between {lo} and {hi}"})


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _encode_data_uri(path: Path, max_bytes: int = MAX_AUDIO_INPUT_BYTES) -> str:
    size = path.stat().st_size
    if size > max_bytes:
        raise ToolInputError([{"path": "inputs", "message": f"{path.name} exceeds {max_bytes} byte limit"}])
    mime = _MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _run_ffmpeg(args: list[str], timeout: float = 120.0) -> None:
    cmd = [_ffmpeg(), "-hide_banner", "-nostdin", "-y", *args]
    try:
        proc = run_bounded(cmd, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"ffmpeg timed out after {timeout:g}s", retryable=True) from exc
    except OutputLimitExceeded as exc:
        raise ProviderError(f"ffmpeg output exceeded limit: {exc}", retryable=False) from exc
    except OSError as exc:
        raise ProviderError(f"ffmpeg could not be started: {exc}", retryable=False) from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode(errors="replace").strip()[-400:]
        raise ProviderError(f"ffmpeg failed ({proc.returncode}): {tail}", retryable=False)


def _extract_wav_16k(src: Path, dest: Path, timeout: float = 120.0) -> Path:
    """Decode any local audio/video file to 16 kHz mono 16-bit PCM WAV."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(
        [
            "-protocol_whitelist",
            "file",
            "-i",
            str(src),
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(dest),
        ],
        timeout=timeout,
    )
    return dest


def _convert_audio(
    src: Path,
    dest: Path,
    output_format: str,
    *,
    metadata: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> Path:
    """Transcode or remux local audio to `output_format`, optionally embedding container metadata."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    codec_args = _FFMPEG_AUDIO_CODECS[output_format]
    meta_args: list[str] = []
    for k, v in (metadata or {}).items():
        meta_args.extend(["-metadata", f"{k}={v}"])
    extra = ["-movflags", "+faststart"] if output_format == "m4a" else []
    _run_ffmpeg(
        [
            "-protocol_whitelist",
            "file",
            "-i",
            str(src),
            "-vn",
            "-sn",
            "-dn",
            *codec_args,
            *meta_args,
            *extra,
            str(dest),
        ],
        timeout=timeout,
    )
    return dest


def _probe_duration_ms(path: Path) -> int:
    """Return audio duration in milliseconds via `wave` for WAV or `render.probe` for other containers."""
    if path.suffix.lower() == ".wav":
        try:
            return wav_duration_ms(path)
        except wave.Error:
            pass
    try:
        info = render_probe(path)
        raw = (info.get("format") or {}).get("duration")
        if raw is not None:
            return round(float(raw) * 1000)
    except (RenderError, OSError, ValueError, subprocess.SubprocessError):
        pass
    return 0


def _extract_url(value: Any) -> str | None:
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        return value
    if isinstance(value, dict):
        url = value.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    return None


def _parse_stem_urls(output: Any) -> dict[str, str]:
    """Normalize Replicate/fal Demucs outputs into `{stem_name: url}`."""
    if not isinstance(output, dict):
        return {}
    container = output.get("stems") if isinstance(output.get("stems"), dict) else output
    urls: dict[str, str] = {}
    for key, value in container.items():
        url = _extract_url(value)
        if url:
            urls[str(key)] = url
    return urls


# ---------------------------------------------------------------------------
# 1 & 2. StemSplitTool & VocalRemoveTool (Demucs v4, MIT)
# ---------------------------------------------------------------------------


class StemSplitTool(Tool):
    """Separate audio into stems (vocals/drums/bass/other or 2-stem vocals/no_vocals) via Demucs (MIT)."""

    name: ClassVar[str] = "stem-split"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Separate audio into vocals, drums, bass, and other stems (or 2-stem vocals/instrumental) using Demucs (MIT)."
    )
    inputs: ClassVar[dict[str, str]] = {"audio": "audio/*,video/*"}
    license: ClassVar[str] = "MIT"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["4-stem", "2-stem"],
                "default": "4-stem",
                "description": "4-stem (vocals, drums, bass, other) or 2-stem (vocals, no_vocals).",
            },
            "stems": {
                "type": "array",
                "items": {"type": "string", "enum": ["vocals", "drums", "bass", "other", "no_vocals"]},
                "uniqueItems": True,
                "minItems": 1,
                "description": "Subset of stems to output; defaults to all stems for the chosen mode.",
            },
            "model": {
                "type": "string",
                "enum": list(DEMUCS_MODELS),
                "default": "htdemucs",
                "description": "Demucs model architecture (MIT code).",
            },
            "output_format": {
                "type": "string",
                "enum": list(STEM_OUTPUT_FORMATS),
                "default": "wav",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
            },
        },
    }

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        replicate_client: ReplicateClient | None = None,
        fal_client: FalClient | None = None,
        replicate_model: str | None = None,
        fal_model: str | None = None,
    ) -> None:
        self._settings = settings
        self._replicate_client = replicate_client
        self._fal_client = fal_client
        self._replicate_model = (
            replicate_model or os.environ.get("VS_DEMUCS_REPLICATE_MODEL") or DEFAULT_DEMUCS_REPLICATE_MODEL
        )
        self._fal_model = fal_model or os.environ.get("VS_DEMUCS_FAL_MODEL") or DEFAULT_DEMUCS_FAL_MODEL

    def _local_available(self) -> bool:
        return find_spec("demucs") is not None or shutil.which("demucs") is not None

    def available(self) -> tuple[bool, str]:
        settings = _load_settings(self._settings)
        if (
            self._replicate_client is not None
            or self._fal_client is not None
            or settings.replicate_api_token
            or settings.fal_api_key
            or self._local_available()
        ):
            return True, ""
        return False, "requires VS_REPLICATE_API_TOKEN, VS_FAL_API_KEY, or local 'demucs' package"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _require_input_file(inputs, "audio", errors)
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        _validate_enum(params, "mode", ("4-stem", "2-stem"), errors)
        _validate_enum(params, "model", DEMUCS_MODELS, errors)
        _validate_enum(params, "output_format", STEM_OUTPUT_FORMATS, errors)
        _validate_enum(params, "backend", ("auto", "replicate", "fal", "local"), errors)

        mode = params.get("mode", "4-stem")
        allowed_stems = STEMS_2 if mode == "2-stem" else STEMS_4
        if "stems" in params and params["stems"] is not None:
            stems = params["stems"]
            if not isinstance(stems, list) or not stems:
                errors.append({"path": "params.stems", "message": "must be a non-empty list of stem names"})
            else:
                seen: set[str] = set()
                for idx, stem in enumerate(stems):
                    if not isinstance(stem, str) or stem not in allowed_stems:
                        errors.append(
                            {
                                "path": f"params.stems[{idx}]",
                                "message": f"invalid stem {stem!r} for {mode} mode; choose from {list(allowed_stems)}",
                            }
                        )
                    elif stem in seen:
                        errors.append({"path": f"params.stems[{idx}]", "message": f"duplicate stem {stem!r}"})
                    else:
                        seen.add(stem)
        if errors:
            raise ToolInputError(errors)

    def _resolve_backend(self, requested: str, settings: Settings) -> str:
        if requested != "auto":
            if requested == "replicate" and self._replicate_client is None and not settings.replicate_api_token:
                raise ProviderError("stem-split: VS_REPLICATE_API_TOKEN is not set", retryable=False)
            if requested == "fal" and self._fal_client is None and not settings.fal_api_key:
                raise ProviderError("stem-split: VS_FAL_API_KEY is not set", retryable=False)
            if requested == "local" and not self._local_available():
                raise ProviderError("stem-split: local 'demucs' package is not installed", retryable=False)
            return requested
        if self._replicate_client is not None or settings.replicate_api_token:
            return "replicate"
        if self._fal_client is not None or settings.fal_api_key:
            return "fal"
        if self._local_available():
            return "local"
        raise ProviderError(
            "stem-split: no backend available (set VS_REPLICATE_API_TOKEN, VS_FAL_API_KEY, or install demucs)",
            retryable=False,
        )

    def _run_replicate(
        self,
        audio_path: Path,
        *,
        mode: str,
        model: str,
        requested_stems: list[str],
        output_format: str,
        out_dir: Path,
        settings: Settings,
    ) -> dict[str, Path]:
        owns = self._replicate_client is None
        client = self._replicate_client or ReplicateClient(
            settings.replicate_api_token, timeout_s=settings.replicate_timeout_s
        )
        try:
            payload: dict[str, Any] = {
                "audio": _encode_data_uri(audio_path),
                "model_name": model,
                "output_format": output_format,
                "stem": "vocals" if mode == "2-stem" else "none",
            }
            output = client.run(self._replicate_model, payload)
            urls = _parse_stem_urls(output)
            if not urls:
                raise ProviderError("stem-split: Replicate returned no stem URLs", retryable=False)
            paths: dict[str, Path] = {}
            for stem in requested_stems:
                url = urls.get(stem)
                if url is None and stem == "no_vocals":
                    url = urls.get("accompaniment") or urls.get("instrumental")
                if not url:
                    raise ProviderError(f"stem-split: Replicate response missing stem {stem!r}", retryable=False)
                dest = out_dir / f"{stem}.{output_format}"
                client.download(url, dest, MAX_AUDIO_DOWNLOAD_BYTES)
                paths[stem] = dest
            return paths
        finally:
            if owns:
                client.close()

    def _run_fal(
        self,
        audio_path: Path,
        *,
        mode: str,
        model: str,
        requested_stems: list[str],
        output_format: str,
        out_dir: Path,
        settings: Settings,
    ) -> dict[str, Path]:
        owns = self._fal_client is None
        client = self._fal_client or FalClient(settings.fal_api_key)
        try:
            payload: dict[str, Any] = {
                "audio_url": _encode_data_uri(audio_path),
                "model": model,
                "output_format": output_format,
            }
            if mode == "2-stem":
                payload["two_stems"] = "vocals"
            output = client.run(self._fal_model, payload)
            urls = _parse_stem_urls(output)
            if not urls:
                raise ProviderError("stem-split: fal.ai returned no stem URLs", retryable=False)
            paths: dict[str, Path] = {}
            for stem in requested_stems:
                url = urls.get(stem)
                if url is None and stem == "no_vocals":
                    url = urls.get("accompaniment") or urls.get("instrumental")
                if not url:
                    raise ProviderError(f"stem-split: fal.ai response missing stem {stem!r}", retryable=False)
                dest = out_dir / f"{stem}.{output_format}"
                client.download(url, dest, MAX_AUDIO_DOWNLOAD_BYTES)
                paths[stem] = dest
            return paths
        finally:
            if owns:
                client.close()

    def _run_local(
        self,
        audio_path: Path,
        *,
        mode: str,
        model: str,
        requested_stems: list[str],
        output_format: str,
        out_dir: Path,
    ) -> dict[str, Path]:
        demucs_bin = shutil.which("demucs")
        base_cmd = [demucs_bin] if demucs_bin else [sys.executable, "-m", "demucs.separate"]
        with tempfile.TemporaryDirectory(prefix="vs-demucs-") as tmp:
            tmp_dir = Path(tmp)
            cmd = [*base_cmd, "-n", model, "-o", str(tmp_dir)]
            if mode == "2-stem":
                cmd.append("--two-stems=vocals")
            if output_format == "mp3":
                cmd.append("--mp3")
            elif output_format == "flac":
                cmd.append("--flac")
            cmd.append(str(audio_path))
            try:
                proc = run_bounded(cmd, text=True, timeout=600)
            except subprocess.TimeoutExpired as exc:
                raise ProviderError("stem-split: local demucs timed out", retryable=True) from exc
            except OutputLimitExceeded as exc:
                raise ProviderError(f"stem-split: demucs output exceeded limit: {exc}", retryable=False) from exc
            except OSError as exc:
                raise ProviderError(f"stem-split: could not launch demucs: {exc}", retryable=False) from exc
            if proc.returncode != 0:
                raise ProviderError(f"stem-split: demucs failed: {proc.stderr[-300:]}", retryable=False)
            stem_dir = tmp_dir / model / audio_path.stem
            paths: dict[str, Path] = {}
            for stem in requested_stems:
                candidates = list(stem_dir.glob(f"{stem}.*")) if stem_dir.is_dir() else []
                if not candidates:
                    raise ProviderError(f"stem-split: local demucs did not produce {stem!r}", retryable=False)
                src_stem = candidates[0]
                dest = out_dir / f"{stem}.{output_format}"
                if src_stem.suffix.lstrip(".").lower() == output_format:
                    shutil.copy2(src_stem, dest)
                else:
                    _convert_audio(src_stem, dest, output_format)
                paths[stem] = dest
            return paths

    def _execute_split(
        self,
        inputs: dict[str, Path],
        *,
        mode: str,
        model: str,
        requested_stems: list[str],
        output_format: str,
        backend_pref: str,
        out_dir: Path,
    ) -> ToolOutput:
        settings = _load_settings(self._settings)
        backend = self._resolve_backend(backend_pref, settings)

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        src_path = Path(inputs["audio"])

        with tempfile.TemporaryDirectory(prefix="vs-stems-") as scratch:
            audio_path = src_path
            if src_path.suffix.lower() in VIDEO_SUFFIXES:
                audio_path = _extract_wav_16k(src_path, Path(scratch) / f"{src_path.stem}.wav")
            if backend == "replicate":
                stem_paths = self._run_replicate(
                    audio_path,
                    mode=mode,
                    model=model,
                    requested_stems=requested_stems,
                    output_format=output_format,
                    out_dir=out_dir,
                    settings=settings,
                )
            elif backend == "fal":
                stem_paths = self._run_fal(
                    audio_path,
                    mode=mode,
                    model=model,
                    requested_stems=requested_stems,
                    output_format=output_format,
                    out_dir=out_dir,
                    settings=settings,
                )
            else:
                stem_paths = self._run_local(
                    audio_path,
                    mode=mode,
                    model=model,
                    requested_stems=requested_stems,
                    output_format=output_format,
                    out_dir=out_dir,
                )

        files = [stem_paths[s] for s in requested_stems]
        return ToolOutput(
            files=files,
            data={
                "tool": self.name,
                "backend": backend,
                "model": model,
                "mode": mode,
                "output_format": output_format,
                "stems": {s: str(stem_paths[s]) for s in requested_stems},
                "license": self.license,
            },
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        mode = params.get("mode", "4-stem")
        requested_stems = list(params.get("stems") or (STEMS_2 if mode == "2-stem" else STEMS_4))
        return self._execute_split(
            inputs,
            mode=mode,
            model=params.get("model", "htdemucs"),
            requested_stems=requested_stems,
            output_format=params.get("output_format", "wav"),
            backend_pref=params.get("backend", "auto"),
            out_dir=out_dir,
        )


class VocalRemoveTool(StemSplitTool):
    """Remove vocals from audio using Demucs 2-stem mode (MIT), returning an instrumental track."""

    name: ClassVar[str] = "vocal-remove"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Remove vocals from audio to produce an instrumental track (optionally keeping isolated vocals) "
        "using Demucs 2-stem mode (MIT)."
    )
    inputs: ClassVar[dict[str, str]] = {"audio": "audio/*,video/*"}
    license: ClassVar[str] = "MIT"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "keep_vocals": {
                "type": "boolean",
                "default": False,
                "description": "When true, also output the isolated vocals track alongside the instrumental.",
            },
            "model": {
                "type": "string",
                "enum": list(DEMUCS_MODELS),
                "default": "htdemucs",
            },
            "output_format": {
                "type": "string",
                "enum": list(STEM_OUTPUT_FORMATS),
                "default": "wav",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
            },
        },
    }

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _require_input_file(inputs, "audio", errors)
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        _validate_bool(params, "keep_vocals", errors)
        _validate_enum(params, "model", DEMUCS_MODELS, errors)
        _validate_enum(params, "output_format", STEM_OUTPUT_FORMATS, errors)
        _validate_enum(params, "backend", ("auto", "replicate", "fal", "local"), errors)
        if errors:
            raise ToolInputError(errors)

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        keep_vocals = bool(params.get("keep_vocals", False))
        output_format = params.get("output_format", "wav")
        result = self._execute_split(
            inputs,
            mode="2-stem",
            model=params.get("model", "htdemucs"),
            requested_stems=["no_vocals", "vocals"] if keep_vocals else ["no_vocals"],
            output_format=output_format,
            backend_pref=params.get("backend", "auto"),
            out_dir=out_dir,
        )
        raw_no_vocals = Path(result.data["stems"]["no_vocals"])
        instrumental_path = Path(out_dir) / f"instrumental.{output_format}"
        raw_no_vocals.replace(instrumental_path)

        files = [instrumental_path]
        vocals_path: Path | None = None
        if keep_vocals and "vocals" in result.data["stems"]:
            vocals_path = Path(result.data["stems"]["vocals"])
            files.append(vocals_path)

        return ToolOutput(
            files=files,
            data={
                "tool": self.name,
                "backend": result.data["backend"],
                "model": result.data["model"],
                "mode": "2-stem",
                "output_format": output_format,
                "instrumental": str(instrumental_path),
                "vocals": str(vocals_path) if vocals_path is not None else None,
                "license": self.license,
            },
        )


# ---------------------------------------------------------------------------
# 3. TranscribeTool (wraps WhisperAligner, studio.transcript, Deepgram STT)
# ---------------------------------------------------------------------------


class TranscribeTool(Tool):
    """Transcribe audio/video into SRT, VTT, TXT, and word-level JSON using Deepgram or faster-whisper."""

    name: ClassVar[str] = "transcribe"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Transcribe audio or video into word-level JSON, SRT, VTT, and TXT using Deepgram Nova-3 or faster-whisper."
    )
    inputs: ClassVar[dict[str, str]] = {"audio": "audio/*,video/*"}
    license: ClassVar[str] = "MIT"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {
                "type": "string",
                "enum": ["auto", "deepgram", "whisper", "replicate"],
                "default": "auto",
            },
            "formats": {
                "type": "array",
                "items": {"type": "string", "enum": list(TRANSCRIBE_FORMATS)},
                "uniqueItems": True,
                "minItems": 1,
                "default": ["json", "srt", "vtt"],
            },
            "language": {
                "type": ["string", "null"],
                "pattern": "^[a-z]{2,3}$",
                "default": None,
                "description": "ISO 639-1 language code; omit or null for auto-detection.",
            },
            "model": {
                "type": ["string", "null"],
                "maxLength": 200,
                "default": None,
                "description": (
                    "Model name (e.g. 'nova-3' for Deepgram, 'base'/'small' for Whisper, or Replicate slug)."
                ),
            },
            "diarize": {
                "type": "boolean",
                "default": False,
                "description": "Attach per-word speaker labels.",
            },
            "initial_prompt": {
                "type": ["string", "null"],
                "maxLength": 500,
                "default": None,
                "description": "Optional vocabulary/context prompt for Whisper.",
            },
            "max_cost_usd": {
                "type": ["number", "null"],
                "minimum": 0.0,
                "default": None,
                "description": "Optional per-call USD spend cap for paid transcription backends.",
            },
        },
    }

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        http_client: httpx.Client | None = None,
        whisper_model_factory=None,
        budget=None,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._whisper_model_factory = whisper_model_factory
        self._budget = budget

    def available(self) -> tuple[bool, str]:
        settings = _load_settings(self._settings)
        if (
            self._http_client is not None
            or self._whisper_model_factory is not None
            or settings.deepgram_api_key
            or settings.replicate_api_token
            or asr_available()
        ):
            return True, ""
        return (
            False,
            "requires VS_DEEPGRAM_API_KEY, VS_REPLICATE_API_TOKEN, or optional 'asr' extra (faster-whisper)",
        )

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _require_input_file(inputs, "audio", errors)
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        _validate_enum(params, "backend", ("auto", "deepgram", "whisper", "replicate"), errors)
        _validate_bool(params, "diarize", errors)

        if "formats" in params and params["formats"] is not None:
            fmts = params["formats"]
            if not isinstance(fmts, list) or not fmts:
                errors.append({"path": "params.formats", "message": "must be a non-empty list"})
            else:
                seen: set[str] = set()
                for idx, fmt in enumerate(fmts):
                    if not isinstance(fmt, str) or fmt not in TRANSCRIBE_FORMATS:
                        errors.append(
                            {
                                "path": f"params.formats[{idx}]",
                                "message": f"must be one of {list(TRANSCRIBE_FORMATS)}",
                            }
                        )
                    elif fmt in seen:
                        errors.append({"path": f"params.formats[{idx}]", "message": f"duplicate format {fmt!r}"})
                    else:
                        seen.add(fmt)

        lang = params.get("language")
        if lang is not None and (not isinstance(lang, str) or not LANG_PATTERN.match(lang)):
            errors.append({"path": "params.language", "message": "must be a 2-3 letter lowercase ISO language code"})

        model = params.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 200):
            errors.append({"path": "params.model", "message": "must be a non-empty string up to 200 characters"})

        prompt = params.get("initial_prompt")
        if prompt is not None and (not isinstance(prompt, str) or len(prompt) > 500):
            errors.append({"path": "params.initial_prompt", "message": "must be a string up to 500 characters"})

        max_cost = params.get("max_cost_usd")
        if max_cost is not None and (
            isinstance(max_cost, bool) or not isinstance(max_cost, (int, float)) or max_cost < 0
        ):
            errors.append({"path": "params.max_cost_usd", "message": "must be a non-negative number"})

        if params.get("backend") == "replicate":
            if params.get("diarize") is True:
                errors.append(
                    {
                        "path": "params.diarize",
                        "message": "speaker diarization (diarize=True) is not supported by the replicate backend",
                    }
                )
            if isinstance(prompt, str) and prompt.strip():
                errors.append(
                    {
                        "path": "params.initial_prompt",
                        "message": "initial_prompt is not supported by the replicate Whisper backend",
                    }
                )

        if errors:
            raise ToolInputError(errors)

    def _resolve_backend(self, requested: str, settings: Settings) -> str:
        if requested == "deepgram":
            if not settings.deepgram_api_key and self._http_client is None:
                raise ProviderError("transcribe: VS_DEEPGRAM_API_KEY is not set", retryable=False)
            return "deepgram"
        if requested == "whisper":
            if self._whisper_model_factory is None and not asr_available():
                raise ProviderError("transcribe: faster-whisper ('asr' extra) is not installed", retryable=False)
            return "whisper"
        if requested == "replicate":
            if not settings.replicate_api_token and self._http_client is None:
                raise ProviderError("transcribe: VS_REPLICATE_API_TOKEN is not set", retryable=False)
            return "replicate"
        # auto: prefer Deepgram when configured (or injected HTTP client), else local faster-whisper.
        # Paid remote audio upload to Replicate is never chosen silently by auto; require explicit backend="replicate".
        if settings.deepgram_api_key or (self._http_client is not None and self._whisper_model_factory is None):
            return "deepgram"
        if self._whisper_model_factory is not None or asr_available():
            return "whisper"
        raise ProviderError(
            "transcribe: no auto backend available (install the 'asr' extra, set VS_DEEPGRAM_API_KEY, "
            "or explicitly request backend='replicate' to upload audio to Replicate)",
            retryable=False,
        )

    def _transcribe_deepgram(
        self,
        audio_path: Path,
        *,
        api_key: str,
        model: str,
        language: str | None,
        diarize: bool,
    ) -> studio_transcript.Transcript:
        query: dict[str, str] = {
            "model": model,
            "smart_format": "true",
            "punctuate": "true",
        }
        if language:
            query["language"] = language
        else:
            query["detect_language"] = "true"
        if diarize:
            query["diarize"] = "true"

        content_type = _MIME_BY_SUFFIX.get(audio_path.suffix.lower(), "application/octet-stream")
        body = audio_path.read_bytes()
        if len(body) > MAX_AUDIO_INPUT_BYTES:
            raise ProviderError("transcribe: audio exceeds maximum size for Deepgram REST", retryable=False)

        owns = self._http_client is None
        client = self._http_client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0), follow_redirects=False)
        try:
            response = client.post(
                DEEPGRAM_LISTEN_URL,
                params=query,
                headers={"Authorization": f"Token {api_key}", "Content-Type": content_type},
                content=body,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"deepgram listen failed: {exc}", retryable=True) from exc
        finally:
            if owns:
                client.close()

        if response.status_code != 200:
            raise ProviderError(f"deepgram listen: HTTP {response.status_code}", retryable=response.status_code >= 500)
        try:
            payload = response.json()
        except ValueError as exc:
            raise ProviderError("deepgram listen: malformed JSON response", retryable=False) from exc

        channels = ((payload.get("results") or {}).get("channels")) or []
        channel0 = channels[0] if channels else {}
        detected_lang = channel0.get("detected_language") or language
        alternatives = channel0.get("alternatives") or []
        alt0 = alternatives[0] if alternatives else {}
        raw_words = alt0.get("words") or []

        words: list[eo.Word] = []
        speakers: list[int] = []
        has_speakers = False
        for item in raw_words:
            text = str(item.get("punctuated_word") or item.get("word") or "").strip()
            if not text:
                continue
            start_ms = max(0, round(float(item.get("start", 0.0)) * 1000))
            end_ms = max(start_ms + 1, round(float(item.get("end", 0.0)) * 1000))
            if words and start_ms < words[-1].end_ms:
                start_ms = words[-1].end_ms
                end_ms = max(start_ms + 1, end_ms)
            words.append(eo.Word(text, start_ms, end_ms))
            if "speaker" in item and item["speaker"] is not None:
                has_speakers = True
                speakers.append(max(0, int(item["speaker"])))
            else:
                speakers.append(0)

        speaker_labels = tuple(speakers) if (diarize and has_speakers and len(speakers) == len(words)) else None
        return studio_transcript.Transcript(
            words=tuple(words),
            language=detected_lang,
            model=model,
            speaker_labels=speaker_labels,
        )

    def _transcribe_whisper(
        self,
        audio_path: Path,
        *,
        model: str,
        language: str | None,
        diarize: bool,
        initial_prompt: str | None,
    ) -> studio_transcript.Transcript:
        aligner = WhisperAligner(model_size=model, model_factory=self._whisper_model_factory)
        with tempfile.TemporaryDirectory(prefix="vs-transcribe-") as scratch:
            wav_path = audio_path
            if audio_path.suffix.lower() != ".wav":
                wav_path = _extract_wav_16k(audio_path, Path(scratch) / "audio.wav")
            aligned_words = aligner.words(wav_path, language=language, initial_prompt=initial_prompt)
            words = tuple(eo.Word(w.text, w.start_ms, w.end_ms) for w in aligned_words)
            speaker_labels: tuple[int, ...] | None = None
            if diarize and words:
                try:
                    estimated = supported_wav_labels(wav_path, words)
                    if estimated is not None:
                        speaker_labels = tuple(estimated)
                except (OSError, ValueError, ArithmeticError):
                    speaker_labels = None
        return studio_transcript.Transcript(
            words=words,
            language=aligner.language or language,
            model=model,
            speaker_labels=speaker_labels,
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        settings = _load_settings(self._settings)
        backend = self._resolve_backend(params.get("backend", "auto"), settings)
        formats = list(params.get("formats") or ["json", "srt", "vtt"])
        language = params.get("language")
        diarize = bool(params.get("diarize", False))
        initial_prompt = params.get("initial_prompt")
        src_path = Path(inputs["audio"])

        cost_estimate: dict[str, Any] | None = None
        if backend == "deepgram":
            model = params.get("model") or DEEPGRAM_STT_DEFAULT_MODEL
            transcript = self._transcribe_deepgram(
                src_path,
                api_key=settings.deepgram_api_key or "test-key",
                model=model,
                language=language,
                diarize=diarize,
            )
        elif backend == "replicate":
            from video_studio.providers.budget import BudgetCapExceeded, CostBudget

            if diarize:
                raise ToolInputError(
                    [{"path": "params.diarize", "message": "diarize=True is not supported by the replicate backend"}]
                )
            if isinstance(initial_prompt, str) and initial_prompt.strip():
                raise ToolInputError(
                    [
                        {
                            "path": "params.initial_prompt",
                            "message": "initial_prompt is not supported by the replicate Whisper backend",
                        }
                    ]
                )
            model = params.get("model") or settings.replicate_whisper_model or DEFAULT_REPLICATE_WHISPER_MODEL
            duration_ms = _probe_duration_ms(src_path)
            duration_s = duration_ms / 1000.0 if duration_ms > 0 else None
            probe_aligner = ReplicateWhisperAligner(settings.replicate_api_token or "test-key", model=model)
            est_obj = probe_aligner.estimate_cost(duration_s)
            if est_obj.estimated_usd is None or est_obj.unit_price_usd is None or est_obj.quantity is None:
                raise ProviderError(
                    f"transcribe: cannot bound L40S compute cost for Replicate model {model!r}; refusing unpriced upload",
                    retryable=False,
                )
            upper_bound_usd = float(est_obj.estimated_usd)
            upper_bound_compute_s = float(est_obj.quantity)
            cost_estimate = {
                **est_obj.to_dict(),
                "upper_bound_usd": upper_bound_usd,
                "upper_bound_compute_s": upper_bound_compute_s,
            }
            server_cap = float(settings.replicate_max_usd_per_job)
            request_cap = float(params["max_cost_usd"]) if params.get("max_cost_usd") is not None else None
            effective_cap = min(server_cap, request_cap) if request_cap is not None else server_cap
            if self._budget is not None:
                effective_cap = min(effective_cap, float(self._budget.max_usd))
            if upper_bound_usd > effective_cap:
                raise ProviderError(
                    "transcribe: Replicate budget cap exceeded: Whisper L40S compute upper bound "
                    f"(${upper_bound_usd:.6f} for {upper_bound_compute_s:g}s at ${est_obj.unit_price_usd:.6f}/s) "
                    f"exceeds cap ${effective_cap:.6f}; refusing call because limit cannot be enforced",
                    retryable=False,
                )
            budget = self._budget or CostBudget(max_usd=effective_cap, provider="replicate", model=model)
            try:
                reservation = budget.reserve(
                    upper_bound_usd,
                    what=f"transcribe:replicate:{model}",
                    provider="replicate",
                    model=model,
                )
            except BudgetCapExceeded as exc:
                raise ProviderError(f"transcribe: Replicate budget cap exceeded: {exc}", retryable=False) from exc

            rep_client = (
                ReplicateClient(
                    settings.replicate_api_token or "test-key",
                    client=self._http_client,
                    poll_interval_s=0.0,
                    timeout_s=upper_bound_compute_s,
                )
                if self._http_client is not None
                else None
            )
            aligner = ReplicateWhisperAligner(
                settings.replicate_api_token or "test-key",
                model=model,
                client=rep_client,
            )

            def _record_prediction_id(pred: dict[str, Any]) -> None:
                nonlocal reservation
                pid = pred.get("id") if isinstance(pred, dict) else None
                if isinstance(pid, str) and pid.strip():
                    reservation = budget.record_request(reservation, pid.strip())

            try:
                aligned_words = aligner.words(
                    src_path,
                    language=language,
                    timeout_s=upper_bound_compute_s,
                    on_prediction_created=_record_prediction_id,
                )
            except ProviderError as exc:
                if not exc.retryable and not aligner.last_prediction_id:
                    budget.release(reservation, note=str(exc)[:100])
                else:
                    budget.mark_uncertain(
                        reservation,
                        note=str(exc)[:100],
                        provider_request_id=aligner.last_prediction_id,
                    )
                raise

            pred_id = aligner.last_prediction_id
            predict_time_s = aligner.last_predict_time_s
            if predict_time_s is not None:
                actual_usd = round(predict_time_s * float(est_obj.unit_price_usd), 6)
                budget.settle(
                    reservation,
                    actual_usd,
                    provider_request_id=pred_id,
                    provider_meta={
                        "predict_time_s": predict_time_s,
                        "unit": "compute_second",
                        "unit_price_usd": est_obj.unit_price_usd,
                        "hardware": "nvidia-l40s",
                        "cost_basis": "measured_predict_time",
                    },
                )
                cost_estimate["actual_usd"] = actual_usd
                cost_estimate["predict_time_s"] = predict_time_s
                cost_estimate["cost_basis"] = "measured_predict_time"
            else:
                # Replicate did not return `metrics.predict_time`: never settle an audio-length guess as
                # actual spend; keep the upper-bound reservation held fail-closed with the prediction ID.
                budget.mark_uncertain(
                    reservation,
                    note="replicate prediction missing metrics.predict_time",
                    provider_request_id=pred_id,
                    provider_meta={
                        "upper_bound_usd": upper_bound_usd,
                        "upper_bound_compute_s": upper_bound_compute_s,
                        "cost_basis": "estimated_upper_bound",
                    },
                )
                cost_estimate["actual_usd"] = None
                cost_estimate["cost_basis"] = "estimated_upper_bound"
            if pred_id:
                cost_estimate["provider_request_id"] = pred_id
            transcript = studio_transcript.Transcript(
                words=tuple(eo.Word(w.text, w.start_ms, w.end_ms) for w in aligned_words),
                language=aligner.language or language,
                model=model,
                speaker_labels=None,
            )
        else:
            model = params.get("model") or settings.upload_whisper_model
            transcript = self._transcribe_whisper(
                src_path,
                model=model,
                language=language,
                diarize=diarize,
                initial_prompt=initial_prompt,
            )

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        written_files: list[Path] = []
        for fmt in formats:
            body, _content_type = studio_transcript.render(transcript, fmt)
            dest = out_dir / f"transcript.{fmt}"
            dest.write_text(body, encoding="utf-8")
            written_files.append(dest)

        words_payload = [
            {
                "index": idx,
                "text": w.text,
                "start_ms": w.start_ms,
                "end_ms": w.end_ms,
                **({"speaker": transcript.speaker_labels[idx]} if transcript.speaker_labels is not None else {}),
            }
            for idx, w in enumerate(transcript.words)
        ]
        cues_payload = [{"start_ms": a, "end_ms": b, "text": t} for a, b, t in studio_transcript.cues(transcript.words)]

        provider_rights = {
            "whisper": "MIT (faster-whisper / Whisper weights)",
            "deepgram": "Commercial API (Deepgram Nova)",
            "replicate": "Commercial API (Replicate hosted Whisper)",
        }.get(backend, f"Commercial API ({backend})")

        return ToolOutput(
            files=written_files,
            data={
                "tool": self.name,
                "backend": backend,
                "model": transcript.model,
                "language": transcript.language,
                "word_count": len(transcript.words),
                "duration_ms": transcript.duration_ms,
                "text": studio_transcript.to_txt(transcript.words).strip(),
                "words": words_payload,
                "cues": cues_payload,
                "formats": formats,
                "license": self.license,
                "provider_license": provider_rights,
                **({"cost_estimate": cost_estimate} if cost_estimate is not None else {}),
            },
        )


# ---------------------------------------------------------------------------
# 4. TTSTool (wraps DeepgramTTS, FishAudioTTS, KokoroProcessTTS, EspeakTTS)
# ---------------------------------------------------------------------------


class TTSTool(Tool):
    """Synthesize speech from text by wrapping Video Studio's existing TTS providers."""

    name: ClassVar[str] = "tts"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Synthesize speech audio from text using Video Studio's TTS providers "
        "(Deepgram Aura, Fish Audio, Kokoro, or eSpeak NG)."
    )
    inputs: ClassVar[dict[str, str]] = {}
    license: ClassVar[str] = "Apache-2.0"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["text"],
        "properties": {
            "text": {
                "type": "string",
                "minLength": 1,
                "maxLength": 5000,
                "description": "Text to synthesize into speech.",
            },
            "provider": {
                "type": "string",
                "enum": [
                    "auto",
                    "espeak",
                    "kokoro",
                    "fish_audio",
                    "deepgram",
                    "openai",
                    "elevenlabs",
                    "fal",
                    "replicate",
                ],
                "default": "auto",
            },
            "voice": {
                "type": ["string", "null"],
                "maxLength": 128,
                "default": None,
                "description": "Voice identifier (provider-specific, e.g. 'en-us', 'af_heart', or Fish voice id).",
            },
            "model": {
                "type": ["string", "null"],
                "maxLength": 128,
                "default": None,
                "description": "Model name (e.g. 'aura-2-thalia-en' for Deepgram or 's2.1-pro-free' for Fish Audio).",
            },
            "speed": {
                "type": "number",
                "minimum": 0.5,
                "maximum": 2.0,
                "default": 1.0,
            },
            "output_format": {
                "type": "string",
                "enum": list(SPEECH_OUTPUT_FORMATS),
                "default": "wav",
            },
        },
    }

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        http_client: httpx.Client | None = None,
        tts_provider: TTSProvider | None = None,
    ) -> None:
        self._settings = settings
        self._http_client = http_client
        self._tts_provider = tts_provider

    def _kokoro_ready(self, settings: Settings) -> bool:
        return settings.kokoro_model.is_file() and settings.kokoro_voices.is_file()

    def available(self) -> tuple[bool, str]:
        settings = _load_settings(self._settings)
        if (
            self._tts_provider is not None
            or settings.deepgram_api_key
            or settings.fish_api_key
            or settings.openai_api_key
            or bool(settings.elevenlabs_api_key and settings.elevenlabs_voice_id)
            or settings.fal_api_key
            or settings.replicate_api_token
            or self._kokoro_ready(settings)
            or shutil.which("espeak-ng") is not None
        ):
            return True, ""
        return (
            False,
            "requires a configured TTS key (Deepgram, Fish, OpenAI, ElevenLabs, fal, Replicate), Kokoro, or espeak-ng",
        )

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            errors.append({"path": "params.text", "message": "must be a non-empty string"})
        elif len(text) > 5000:
            errors.append({"path": "params.text", "message": "must be at most 5000 characters"})
        _validate_enum(
            params,
            "provider",
            ("auto", "espeak", "kokoro", "fish_audio", "deepgram", "openai", "elevenlabs", "fal", "replicate"),
            errors,
        )
        _validate_enum(params, "output_format", SPEECH_OUTPUT_FORMATS, errors)
        _validate_number(params, "speed", 0.5, 2.0, errors)
        if params.get("provider") == "elevenlabs" and "speed" in params:
            from video_studio.voices import check_speed_for_provider

            raw_speed = params["speed"]
            if isinstance(raw_speed, (int, float)) and not isinstance(raw_speed, bool):
                sp_err = check_speed_for_provider("elevenlabs", float(raw_speed))
                if sp_err:
                    errors.append({"path": "params.speed", "message": sp_err})

        voice = params.get("voice")
        if voice is not None and (not isinstance(voice, str) or not voice.strip() or len(voice) > 128):
            errors.append({"path": "params.voice", "message": "must be a non-empty string up to 128 characters"})
        model = params.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 128):
            errors.append({"path": "params.model", "message": "must be a non-empty string up to 128 characters"})
        if errors:
            raise ToolInputError(errors)

    def _build_provider(
        self,
        requested: str,
        *,
        voice: str | None,
        model: str | None,
        speed: float,
        settings: Settings,
    ) -> tuple[str, TTSProvider]:
        if self._tts_provider is not None:
            return getattr(self._tts_provider, "name", "custom"), self._tts_provider

        provider_name = requested
        if provider_name == "auto":
            configured_ready = {
                "deepgram": bool(settings.deepgram_api_key),
                "fish_audio": bool(settings.fish_api_key),
                "openai": bool(settings.openai_api_key),
                "elevenlabs": bool(settings.elevenlabs_api_key and (voice or settings.elevenlabs_voice_id)),
                "fal": bool(settings.fal_api_key),
                "replicate": bool(settings.replicate_api_token),
                "kokoro": self._kokoro_ready(settings),
                "espeak": shutil.which("espeak-ng") is not None,
            }
            if configured_ready.get(settings.tts_provider):
                provider_name = settings.tts_provider
            else:
                for candidate in (
                    "deepgram",
                    "fish_audio",
                    "openai",
                    "elevenlabs",
                    "fal",
                    "replicate",
                    "kokoro",
                    "espeak",
                ):
                    if configured_ready[candidate]:
                        provider_name = candidate
                        break
                else:
                    raise ProviderError("tts: no configured or local TTS provider is available", retryable=False)

        if provider_name == "kokoro":
            chosen_voice = voice or settings.kokoro_voice
            return "kokoro", KokoroProcessTTS(
                shlex.split(settings.kokoro_command),
                settings.kokoro_model.resolve(),
                settings.kokoro_voices.resolve(),
                voice=chosen_voice,
                speed=speed,
                lang=kokoro_language_for(chosen_voice),
            )

        if provider_name == "elevenlabs":
            from video_studio.voices import check_elevenlabs_voice_allowed, check_speed_for_provider

            speed_problem = check_speed_for_provider("elevenlabs", speed)
            if speed_problem is not None:
                raise ToolInputError([{"path": "params.speed", "message": speed_problem}])
            if voice is not None:
                problem = check_elevenlabs_voice_allowed(settings, voice)
                if problem is not None:
                    raise ProviderError(f"tts: {problem}", retryable=False)

        from video_studio.pipeline import build_tts_provider

        return build_tts_provider(
            settings,
            provider=provider_name,
            voice=voice,
            model=model,
            speed=speed,
            http_client=self._http_client,
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        settings = _load_settings(self._settings)
        text = params["text"].strip()
        speed = float(params.get("speed", 1.0))
        output_format = params.get("output_format", "wav")
        provider_name, provider = self._build_provider(
            params.get("provider", "auto"),
            voice=params.get("voice"),
            model=params.get("model"),
            speed=speed,
            settings=settings,
        )

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="vs-tts-") as scratch:
            wav_path = out_dir / "speech.wav" if output_format == "wav" else Path(scratch) / "speech.wav"
            provider.synthesize(text, wav_path)
            duration_ms = _probe_duration_ms(wav_path)
            if output_format == "wav":
                final_path = wav_path
            else:
                final_path = out_dir / f"speech.{output_format}"
                _convert_audio(wav_path, final_path, output_format)

        active = getattr(provider, "active", provider)
        resolved_provider = getattr(active, "name", provider_name)
        spec_obj = getattr(active, "spec", None)
        provider_rights = {
            "espeak": "GPL-3.0 (subprocess CLI)",
            "kokoro": "Apache-2.0 (Kokoro-82M)",
            "fish_audio": "Commercial API (Fish Audio)",
            "deepgram": "Commercial API (Deepgram Aura)",
            "openai": "Commercial API (OpenAI TTS)",
            "elevenlabs": "Commercial API (ElevenLabs)",
        }.get(
            resolved_provider,
            f"Commercial API ({resolved_provider}; {spec_obj.license})"
            if spec_obj is not None
            else f"Commercial API ({resolved_provider})",
        )
        return ToolOutput(
            files=[final_path],
            data={
                "tool": self.name,
                "provider": resolved_provider,
                "voice": getattr(active, "voice", params.get("voice")),
                "model": getattr(active, "model", params.get("model")),
                "speed": speed,
                "duration_ms": duration_ms,
                "characters": len(text),
                "format": output_format,
                "license": self.license,
                "provider_license": provider_rights,
            },
        )


# ---------------------------------------------------------------------------
# 5. VoiceConvertTool (OpenVoice v2 MIT, mandatory consent + AI disclosure)
# ---------------------------------------------------------------------------


class VoiceConvertTool(Tool):
    """Convert speech audio to a consenting target speaker's voice using OpenVoice v2 (MIT)."""

    name: ClassVar[str] = "voice-convert"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Convert speech audio to a consenting target speaker's voice using OpenVoice v2 (MIT), "
        "storing consent attestation and AI disclosure metadata."
    )
    inputs: ClassVar[dict[str, str]] = {"source_audio": "audio/*", "target_voice": "audio/*"}
    license: ClassVar[str] = "MIT"
    needs_consent: ClassVar[bool] = True
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["consent_attestation"],
        "properties": {
            "consent_attestation": {
                "type": "object",
                "additionalProperties": False,
                "required": ["subject_name", "attested_by", "attested_at", "scope", "confirmed"],
                "properties": {
                    "subject_name": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "Name or identifier of the consenting speaker whose voice is targeted.",
                    },
                    "attested_by": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 200,
                        "description": "Person or account holder attesting that affirmative consent was obtained.",
                    },
                    "attested_at": {
                        "type": "string",
                        "format": "date-time",
                        "description": "ISO 8601 timestamp when consent was recorded.",
                    },
                    "scope": {
                        "type": "string",
                        "minLength": 3,
                        "maxLength": 500,
                        "description": "Permitted usage scope for the converted voice output.",
                    },
                    "confirmed": {
                        "type": "boolean",
                        "const": True,
                        "description": "Explicit affirmative confirmation of speaker consent.",
                    },
                },
            },
            "tau": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.3,
                "description": "OpenVoice v2 tone-color conversion temperature.",
            },
            "output_format": {
                "type": "string",
                "enum": list(SPEECH_OUTPUT_FORMATS),
                "default": "wav",
            },
            "backend": {
                "type": "string",
                "enum": ["auto", "replicate", "fal", "local"],
                "default": "auto",
            },
        },
    }

    AI_DISCLOSURE_TEXT: ClassVar[str] = (
        "AI-generated voice conversion (OpenVoice v2, MIT). Synthetic voice created with recorded speaker consent."
    )

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        replicate_client: ReplicateClient | None = None,
        fal_client: FalClient | None = None,
        replicate_model: str | None = None,
        fal_model: str | None = None,
        local_converter=None,
    ) -> None:
        self._settings = settings
        self._replicate_client = replicate_client
        self._fal_client = fal_client
        self._replicate_model = (
            replicate_model or os.environ.get("VS_VOICE_CONVERT_REPLICATE_MODEL") or DEFAULT_OPENVOICE_REPLICATE_MODEL
        )
        self._fal_model = fal_model or os.environ.get("VS_VOICE_CONVERT_FAL_MODEL") or DEFAULT_OPENVOICE_FAL_MODEL
        self._local_converter = local_converter

    def _local_available(self) -> bool:
        return self._local_converter is not None or find_spec("openvoice") is not None

    def available(self) -> tuple[bool, str]:
        settings = _load_settings(self._settings)
        if (
            self._replicate_client is not None
            or self._fal_client is not None
            or settings.replicate_api_token
            or settings.fal_api_key
            or self._local_available()
        ):
            return True, ""
        return False, "requires VS_REPLICATE_API_TOKEN, VS_FAL_API_KEY, or local OpenVoice v2 ('openvoice' package)"

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        _require_input_file(inputs, "source_audio", errors)
        _require_input_file(inputs, "target_voice", errors)
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        _validate_number(params, "tau", 0.0, 1.0, errors)
        _validate_enum(params, "output_format", SPEECH_OUTPUT_FORMATS, errors)
        _validate_enum(params, "backend", ("auto", "replicate", "fal", "local"), errors)

        att = params.get("consent_attestation")
        if not isinstance(att, dict):
            errors.append(
                {
                    "path": "params.consent_attestation",
                    "message": (
                        "required consent_attestation object (subject_name, attested_by, attested_at, scope, confirmed)"
                    ),
                }
            )
        else:
            allowed_att = {"subject_name", "attested_by", "attested_at", "scope", "confirmed"}
            for key in sorted(att.keys()):
                if key not in allowed_att:
                    errors.append({"path": f"params.consent_attestation.{key}", "message": f"unknown field {key!r}"})
            for field_name, min_len, max_len in (
                ("subject_name", 1, 200),
                ("attested_by", 1, 200),
                ("scope", 3, 500),
            ):
                val = att.get(field_name)
                if not isinstance(val, str) or len(val.strip()) < min_len or len(val) > max_len:
                    errors.append(
                        {
                            "path": f"params.consent_attestation.{field_name}",
                            "message": f"must be a string of {min_len}-{max_len} characters",
                        }
                    )
            attested_at = att.get("attested_at")
            if not isinstance(attested_at, str) or not attested_at.strip():
                errors.append(
                    {"path": "params.consent_attestation.attested_at", "message": "must be an ISO 8601 timestamp"}
                )
            else:
                try:
                    datetime.fromisoformat(attested_at.replace("Z", "+00:00"))
                except ValueError:
                    errors.append(
                        {
                            "path": "params.consent_attestation.attested_at",
                            "message": "must be a valid ISO 8601 date-time string",
                        }
                    )
            if att.get("confirmed") is not True:
                errors.append(
                    {
                        "path": "params.consent_attestation.confirmed",
                        "message": "must be true to confirm affirmative speaker consent",
                    }
                )

        if errors:
            raise ToolInputError(errors)

    def _resolve_backend(self, requested: str, settings: Settings) -> str:
        if requested != "auto":
            if requested == "replicate" and self._replicate_client is None and not settings.replicate_api_token:
                raise ProviderError("voice-convert: VS_REPLICATE_API_TOKEN is not set", retryable=False)
            if requested == "fal" and self._fal_client is None and not settings.fal_api_key:
                raise ProviderError("voice-convert: VS_FAL_API_KEY is not set", retryable=False)
            if requested == "local" and not self._local_available():
                raise ProviderError("voice-convert: local OpenVoice v2 package is not installed", retryable=False)
            return requested
        if self._replicate_client is not None or settings.replicate_api_token:
            return "replicate"
        if self._fal_client is not None or settings.fal_api_key:
            return "fal"
        if self._local_available():
            return "local"
        raise ProviderError(
            "voice-convert: no backend available (set VS_REPLICATE_API_TOKEN, VS_FAL_API_KEY, or install openvoice)",
            retryable=False,
        )

    def _run_hosted_replicate(
        self, source_audio: Path, target_voice: Path, tau: float, dest: Path, settings: Settings
    ) -> Path:
        owns = self._replicate_client is None
        client = self._replicate_client or ReplicateClient(
            settings.replicate_api_token, timeout_s=settings.replicate_timeout_s
        )
        try:
            output = client.run(
                self._replicate_model,
                {
                    "audio": _encode_data_uri(source_audio),
                    "reference_speaker": _encode_data_uri(target_voice),
                    "tau": tau,
                },
            )
            url = _extract_url(output)
            if not url and isinstance(output, dict):
                url = _extract_url(output.get("audio")) or _extract_url(output.get("output"))
            if not url and isinstance(output, list) and output:
                url = _extract_url(output[0])
            if not url:
                raise ProviderError("voice-convert: Replicate returned no output audio URL", retryable=False)
            return client.download(url, dest, MAX_AUDIO_DOWNLOAD_BYTES)
        finally:
            if owns:
                client.close()

    def _run_hosted_fal(
        self, source_audio: Path, target_voice: Path, tau: float, dest: Path, settings: Settings
    ) -> Path:
        owns = self._fal_client is None
        client = self._fal_client or FalClient(settings.fal_api_key)
        try:
            output = client.run(
                self._fal_model,
                {
                    "source_audio_url": _encode_data_uri(source_audio),
                    "target_voice_url": _encode_data_uri(target_voice),
                    "tau": tau,
                },
            )
            url = _extract_url(output)
            if not url and isinstance(output, dict):
                url = _extract_url(output.get("audio")) or _extract_url(output.get("output"))
            if not url:
                raise ProviderError("voice-convert: fal.ai returned no output audio URL", retryable=False)
            return client.download(url, dest, MAX_AUDIO_DOWNLOAD_BYTES)
        finally:
            if owns:
                client.close()

    def _run_local(self, source_audio: Path, target_voice: Path, tau: float, dest: Path) -> Path:
        if self._local_converter is not None:
            self._local_converter(source_audio, target_voice, dest, tau)
            if not dest.is_file() or dest.stat().st_size == 0:
                raise ProviderError("voice-convert: local converter produced no audio", retryable=False)
            return dest
        raise ProviderError(
            "voice-convert: local OpenVoice v2 requires configured checkpoint weights "
            "(or use hosted Replicate/fal.ai backend)",
            retryable=False,
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        settings = _load_settings(self._settings)
        backend = self._resolve_backend(params.get("backend", "auto"), settings)
        tau = float(params.get("tau", 0.3))
        output_format = params.get("output_format", "wav")
        source_audio = Path(inputs["source_audio"])
        target_voice = Path(inputs["target_voice"])
        att = params["consent_attestation"]
        attestation_clean = {
            "subject_name": att["subject_name"].strip(),
            "attested_by": att["attested_by"].strip(),
            "attested_at": att["attested_at"].strip(),
            "scope": att["scope"].strip(),
            "confirmed": True,
        }

        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        final_audio = out_dir / f"converted.{output_format}"

        ai_disclosure = {
            "synthetic": True,
            "disclosure": self.AI_DISCLOSURE_TEXT,
            "model": "openvoice-v2",
            "license": self.license,
            "tool": self.name,
            "c2pa_action": "c2pa.converted",
        }
        container_metadata = {
            "comment": self.AI_DISCLOSURE_TEXT,
            "software": "video-studio:voice-convert (openvoice-v2)",
            "ai_generated": "true",
            "ai_model": "openvoice-v2",
            "ai_tool": f"video-studio:{self.name}",
        }

        with tempfile.TemporaryDirectory(prefix="vs-voice-convert-") as scratch:
            raw_out = Path(scratch) / "raw_converted.wav"
            if backend == "replicate":
                self._run_hosted_replicate(source_audio, target_voice, tau, raw_out, settings)
            elif backend == "fal":
                self._run_hosted_fal(source_audio, target_voice, tau, raw_out, settings)
            else:
                self._run_local(source_audio, target_voice, tau, raw_out)
            # Always re-write through ffmpeg to embed AI-generated disclosure metadata in the container.
            _convert_audio(raw_out, final_audio, output_format, metadata=container_metadata)

        duration_ms = _probe_duration_ms(final_audio)
        attestation_record = {
            "tool": self.name,
            "model": "openvoice-v2",
            "license": self.license,
            "consent_attestation": attestation_clean,
            "inputs_sha256": {
                "source_audio": _file_sha256(source_audio),
                "target_voice": _file_sha256(target_voice),
            },
            "output_sha256": _file_sha256(final_audio),
            "ai_disclosure": ai_disclosure,
        }
        attestation_path = out_dir / "consent_attestation.json"
        attestation_path.write_text(json.dumps(attestation_record, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        return ToolOutput(
            files=[final_audio, attestation_path],
            data={
                "tool": self.name,
                "backend": backend,
                "model": "openvoice-v2",
                "license": self.license,
                "tau": tau,
                "format": output_format,
                "duration_ms": duration_ms,
                "consent_attestation": attestation_clean,
                "consent_attestation_file": str(attestation_path),
                "ai_disclosure": ai_disclosure,
            },
        )


# ---------------------------------------------------------------------------
# 6. SfxGenerateTool (deterministic offline procedural SFX + optional fal.ai)
# ---------------------------------------------------------------------------


class SfxGenerateTool(Tool):
    """Deterministic offline procedural SFX synthesizer (plus optional paid commercial fal.ai text-to-SFX)."""

    name: ClassVar[str] = "sfx-generate"
    category: ClassVar[str] = "audio"
    summary: ClassVar[str] = (
        "Generate deterministic offline procedural sound effects "
        "(whoosh, pop, hit, riser, typewriter, click, impact, swoosh) or optional paid commercial text-to-SFX."
    )
    inputs: ClassVar[dict[str, str]] = {}
    license: ClassVar[str] = "MIT"
    needs_consent: ClassVar[bool] = False
    needs_rights: ClassVar[bool] = False
    params_schema: ClassVar[dict[str, Any]] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "backend": {
                "type": "string",
                "enum": ["procedural", "fal"],
                "default": "procedural",
                "description": (
                    "'procedural' (offline deterministic synthesizer) or 'fal' (paid commercial ElevenLabs SFX API)."
                ),
            },
            "preset": {
                "type": "string",
                "enum": list(SFX_PRESETS),
                "description": "Procedural SFX preset (required when backend is 'procedural').",
            },
            "prompt": {
                "type": "string",
                "minLength": 2,
                "maxLength": 450,
                "description": "Text description for hosted commercial text-to-SFX (required when backend is 'fal').",
            },
            "duration_s": {
                "type": "number",
                "minimum": 0.05,
                "maximum": 15.0,
                "description": "Duration in seconds (defaults to each preset's natural length).",
            },
            "pitch_hz": {
                "type": "number",
                "minimum": 30.0,
                "maximum": 8000.0,
                "description": "Base frequency in Hz (procedural backend).",
            },
            "intensity": {
                "type": "number",
                "minimum": 0.1,
                "maximum": 1.0,
                "default": 0.75,
            },
            "direction": {
                "type": "string",
                "enum": ["in", "out", "pass"],
                "default": "pass",
                "description": "Sweep direction for whoosh/swoosh presets.",
            },
            "count": {
                "type": "integer",
                "minimum": 1,
                "maximum": 40,
                "description": "Number of keystrokes for the 'typewriter' preset.",
            },
            "seed": {
                "type": "integer",
                "minimum": 0,
                "maximum": 2147483647,
                "description": "Optional RNG seed; deterministic hash of parameters when omitted.",
            },
            "sample_rate": {
                "type": "integer",
                "enum": [22050, 44100, 48000],
                "default": 44100,
            },
            "channels": {
                "type": "integer",
                "enum": [1, 2],
                "default": 1,
            },
            "gain_db": {
                "type": "number",
                "minimum": -24.0,
                "maximum": 0.0,
                "default": -1.0,
            },
            "prompt_influence": {
                "type": "number",
                "minimum": 0.0,
                "maximum": 1.0,
                "default": 0.3,
                "description": "Prompt adherence weight for hosted fal.ai text-to-SFX.",
            },
            "output_format": {
                "type": "string",
                "enum": ["wav", "mp3"],
                "default": "wav",
            },
        },
    }

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        fal_client: FalClient | None = None,
        fal_model: str | None = None,
    ) -> None:
        self._settings = settings
        self._fal_client = fal_client
        self._fal_model = fal_model or os.environ.get("VS_SFX_FAL_MODEL") or DEFAULT_SFX_FAL_MODEL

    def available(self) -> tuple[bool, str]:
        # Procedural offline synthesizer has zero external requirements and is always available.
        return True, ""

    def validate(self, inputs: dict[str, Path], params: dict[str, Any]) -> None:
        errors: list[dict[str, str]] = []
        if not isinstance(params, dict):
            raise ToolInputError([{"path": "params", "message": "must be a JSON object"}])
        _check_unknown_params(params, self.params_schema, errors)
        _validate_enum(params, "backend", ("procedural", "fal"), errors)
        _validate_enum(params, "preset", SFX_PRESETS, errors)
        _validate_enum(params, "direction", ("in", "out", "pass"), errors)
        _validate_enum(params, "sample_rate", (22050, 44100, 48000), errors)
        _validate_enum(params, "channels", (1, 2), errors)
        _validate_enum(params, "output_format", ("wav", "mp3"), errors)
        _validate_number(params, "duration_s", 0.05, 15.0, errors)
        _validate_number(params, "pitch_hz", 30.0, 8000.0, errors)
        _validate_number(params, "intensity", 0.1, 1.0, errors)
        _validate_number(params, "gain_db", -24.0, 0.0, errors)
        _validate_number(params, "prompt_influence", 0.0, 1.0, errors)
        _validate_number(params, "count", 1, 40, errors, integer=True)
        _validate_number(params, "seed", 0, 2147483647, errors, integer=True)

        backend = params.get("backend", "procedural")
        if backend == "procedural":
            if not params.get("preset"):
                errors.append(
                    {
                        "path": "params.preset",
                        "message": f"required when backend is 'procedural'; choose from {list(SFX_PRESETS)}",
                    }
                )
        elif backend == "fal":
            prompt = params.get("prompt")
            if not isinstance(prompt, str) or len(prompt.strip()) < 2 or len(prompt) > 450:
                errors.append(
                    {
                        "path": "params.prompt",
                        "message": "required 2-450 character prompt when backend is 'fal'",
                    }
                )

        if errors:
            raise ToolInputError(errors)

    def _deterministic_seed(self, params: dict[str, Any]) -> int:
        if params.get("seed") is not None:
            return int(params["seed"])
        canonical = json.dumps(
            {
                "preset": params["preset"],
                "duration_s": params.get("duration_s"),
                "pitch_hz": params.get("pitch_hz"),
                "intensity": params.get("intensity", 0.75),
                "direction": params.get("direction", "pass"),
                "count": params.get("count"),
                "sample_rate": params.get("sample_rate", 44100),
                "channels": params.get("channels", 1),
            },
            sort_keys=True,
        )
        return int.from_bytes(hashlib.sha256(canonical.encode()).digest()[:4], "big") & 0x7FFFFFFF

    def _run_fal(self, params: dict[str, Any], out_dir: Path, settings: Settings) -> ToolOutput:
        if self._fal_client is None and not settings.fal_api_key:
            raise ProviderError("sfx-generate: VS_FAL_API_KEY is not set for hosted fal backend", retryable=False)
        owns = self._fal_client is None
        client = self._fal_client or FalClient(settings.fal_api_key)
        output_format = params.get("output_format", "wav")
        prompt = params["prompt"].strip()
        payload: dict[str, Any] = {
            "text": prompt,
            "prompt_influence": float(params.get("prompt_influence", 0.3)),
        }
        if params.get("duration_s") is not None:
            payload["duration_seconds"] = float(params["duration_s"])
        try:
            result = client.run(self._fal_model, payload)
            url = _extract_url(result) or (_extract_url(result.get("audio")) if isinstance(result, dict) else None)
            if not url:
                raise ProviderError("sfx-generate: fal.ai response missing audio url", retryable=False)
            with tempfile.TemporaryDirectory(prefix="vs-sfx-fal-") as scratch:
                raw_dest = Path(scratch) / "sfx_raw.audio"
                client.download(url, raw_dest, MAX_AUDIO_DOWNLOAD_BYTES)
                final_path = out_dir / f"sfx.{output_format}"
                _convert_audio(raw_dest, final_path, output_format)
        finally:
            if owns:
                client.close()

        return ToolOutput(
            files=[final_path],
            data={
                "tool": self.name,
                "backend": "fal",
                "model": self._fal_model,
                "prompt": prompt,
                "duration_ms": _probe_duration_ms(final_path),
                "format": output_format,
                "license": "Commercial API (fal.ai / ElevenLabs Sound Effects paid tier; production use only)",
            },
        )

    def run(self, inputs: dict[str, Path], params: dict[str, Any], out_dir: Path) -> ToolOutput:
        self.validate(inputs, params)
        settings = _load_settings(self._settings)
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        backend = params.get("backend", "procedural")
        if backend == "fal":
            return self._run_fal(params, out_dir, settings)

        preset = params["preset"]
        duration_s = float(params.get("duration_s", SFX_DEFAULT_DURATION_S[preset]))
        pitch_hz = float(params.get("pitch_hz", SFX_DEFAULT_PITCH_HZ[preset]))
        intensity = float(params.get("intensity", 0.75))
        direction = params.get("direction", "pass")
        count = params.get("count")
        sample_rate = int(params.get("sample_rate", 44100))
        channels = int(params.get("channels", 1))
        gain_db = float(params.get("gain_db", -1.0))
        output_format = params.get("output_format", "wav")
        seed = self._deterministic_seed(params)

        samples = film_sfx.synthesize_sfx_parametric(
            preset=preset,
            duration_s=duration_s,
            pitch_hz=pitch_hz,
            intensity=intensity,
            direction=direction,
            count=count,
            seed=seed,
            sample_rate=sample_rate,
            channels=channels,
            gain_db=gain_db,
        )

        with tempfile.TemporaryDirectory(prefix="vs-sfx-") as scratch:
            wav_path = out_dir / f"sfx_{preset}.wav" if output_format == "wav" else Path(scratch) / f"sfx_{preset}.wav"
            film_sfx.write_wav(samples, wav_path, sample_rate=sample_rate)
            duration_ms = wav_duration_ms(wav_path)
            if output_format == "wav":
                final_path = wav_path
            else:
                final_path = out_dir / f"sfx_{preset}.{output_format}"
                _convert_audio(wav_path, final_path, output_format)

        return ToolOutput(
            files=[final_path],
            data={
                "tool": self.name,
                "backend": "procedural",
                "preset": preset,
                "duration_ms": duration_ms,
                "pitch_hz": pitch_hz,
                "intensity": intensity,
                "direction": direction,
                "sample_rate": sample_rate,
                "channels": channels,
                "seed": seed,
                "format": output_format,
                "sha256": _file_sha256(final_path),
                "license": self.license,
            },
        )
