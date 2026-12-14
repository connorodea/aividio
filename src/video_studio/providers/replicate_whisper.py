"""Replicate-hosted Whisper transcription adapter with cost estimation and canonical `Word` output."""

from __future__ import annotations

import base64
import json
import math
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from video_studio import ingest
from video_studio.align import Word
from video_studio.path_guard import PathGuardError, require_regular_file
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import CostEstimate, estimate_model_cost
from video_studio.providers.replicate import ReplicateClient

DEFAULT_REPLICATE_WHISPER_MODEL = (
    "vaibhavs10/incredibly-fast-whisper:c6433aab18b7318bbae316495f1a097fc067deef7d59dc2f33e45077ae5956c7"
)
APPROVED_REPLICATE_WHISPER_MODELS: frozenset[str] = frozenset({DEFAULT_REPLICATE_WHISPER_MODEL})
MAX_AUDIO_INPUT_BYTES = 50 * 1024 * 1024
# Replicate bills `vaibhavs10/incredibly-fast-whisper` by Nvidia L40S GPU compute time ($0.000975/s),
# NOT audio duration. Because `POST /v1/predictions` uses `Prefer: wait=10` and cold starts cannot be
# interrupted reliably below 30s, we reserve an enforceable compute-time upper bound and reconcile actual
# `metrics.predict_time` after completion.
MIN_COMPUTE_UPPER_BOUND_S = 30.0
MAX_COMPUTE_UPPER_BOUND_S = 300.0


def compute_upper_bound_seconds(audio_duration_s: float | None) -> float | None:
    """Return an enforceable L40S GPU compute-time upper bound (seconds) for `audio_duration_s`, or None."""
    if audio_duration_s is None or isinstance(audio_duration_s, bool):
        return None
    if not isinstance(audio_duration_s, (int, float)) or not math.isfinite(audio_duration_s) or audio_duration_s <= 0:
        return None
    return min(MAX_COMPUTE_UPPER_BOUND_S, max(MIN_COMPUTE_UPPER_BOUND_S, float(math.ceil(audio_duration_s)) + 30.0))

_ISO_TO_WHISPER_LANGUAGE: dict[str, str] = {
    "en": "english",
    "es": "spanish",
    "fr": "french",
    "de": "german",
    "it": "italian",
    "pt": "portuguese",
    "nl": "dutch",
    "pl": "polish",
    "ru": "russian",
    "ja": "japanese",
    "ko": "korean",
    "zh": "chinese",
    "hi": "hindi",
    "ar": "arabic",
    "tr": "turkish",
    "sv": "swedish",
    "da": "danish",
    "no": "norwegian",
    "fi": "finnish",
    "uk": "ukrainian",
    "vi": "vietnamese",
}


def validate_replicate_whisper_model(model: str) -> str:
    """Require an approved, pinned Replicate Whisper model version."""
    cleaned = (model or "").strip()
    if cleaned not in APPROVED_REPLICATE_WHISPER_MODELS:
        approved = ", ".join(sorted(APPROVED_REPLICATE_WHISPER_MODELS))
        raise ProviderError(
            f"replicate whisper: unapproved or unpinned model {model!r}; approved versions: {approved}",
            retryable=False,
        )
    return cleaned


def _normalize_whisper_language(language: str | None) -> str | None:
    if not language:
        return None
    cleaned = language.strip().lower()
    if not cleaned or cleaned == "none":
        return None
    base = cleaned.split("-", 1)[0]
    return _ISO_TO_WHISPER_LANGUAGE.get(base, cleaned)


_MIME_BY_SUFFIX: dict[str, str] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}


def parse_replicate_whisper_output(output: Any) -> list[Word]:
    """Normalize Replicate Whisper output (words, segments, chunks, or JSON string) into monotonic `Word`s."""
    if isinstance(output, str):
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError as exc:
            raise ProviderError("replicate whisper: returned non-JSON string output", retryable=False) from exc
        return parse_replicate_whisper_output(parsed)

    raw_items: list[tuple[str, float, float]] = []
    if isinstance(output, dict):
        if isinstance(output.get("words"), list) and output["words"]:
            for item in output["words"]:
                if isinstance(item, dict):
                    raw_items.append(
                        (
                            str(item.get("word") or item.get("text") or "").strip(),
                            float(item.get("start", 0.0)),
                            float(item.get("end", 0.0)),
                        )
                    )
        elif isinstance(output.get("chunks"), list) and output["chunks"]:
            for item in output["chunks"]:
                if not isinstance(item, dict):
                    continue
                ts = item.get("timestamp")
                if isinstance(ts, list | tuple) and len(ts) >= 2:
                    start = float(ts[0] or 0.0)
                    end = float(ts[1] if ts[1] is not None else start)
                else:
                    start = float(item.get("start", 0.0))
                    end = float(item.get("end", start))
                raw_items.append((str(item.get("text") or item.get("word") or "").strip(), start, end))
        elif isinstance(output.get("segments"), list):
            for seg in output["segments"]:
                if not isinstance(seg, dict):
                    continue
                for item in seg.get("words") or []:
                    if isinstance(item, dict):
                        raw_items.append(
                            (
                                str(item.get("word") or item.get("text") or "").strip(),
                                float(item.get("start", 0.0)),
                                float(item.get("end", 0.0)),
                            )
                        )
    elif isinstance(output, list):
        for item in output:
            if isinstance(item, dict):
                raw_items.append(
                    (
                        str(item.get("word") or item.get("text") or "").strip(),
                        float(item.get("start", 0.0)),
                        float(item.get("end", 0.0)),
                    )
                )

    raw_words: list[Word] = []
    for text, start_s, end_s in raw_items:
        if not text:
            continue
        start_ms = max(0, round(start_s * 1000))
        end_ms = max(start_ms + 1, round(end_s * 1000))
        raw_words.append(Word(text=text, start_ms=start_ms, end_ms=end_ms))

    raw_words.sort(key=lambda w: (w.start_ms, w.end_ms))
    clamped: list[Word] = []
    for word in raw_words:
        start = word.start_ms
        if clamped and start < clamped[-1].end_ms:
            start = clamped[-1].end_ms
        end = max(start + 1, word.end_ms)
        clamped.append(Word(word.text, start, end))
    return clamped


class ReplicateWhisperAligner:
    """Transcribe audio into word-level timestamps using Replicate's hosted Whisper model."""

    name = "replicate_whisper"

    def __init__(
        self,
        api_token: str,
        *,
        model: str = DEFAULT_REPLICATE_WHISPER_MODEL,
        batch_size: int = 24,
        client: ReplicateClient | None = None,
    ) -> None:
        self._api_token = api_token
        self.model = validate_replicate_whisper_model(model or DEFAULT_REPLICATE_WHISPER_MODEL)
        self.batch_size = batch_size
        self._client = client
        self.language: str | None = None
        self.last_prediction_id: str | None = None
        self.last_predict_time_s: float | None = None

    def estimate_cost(
        self,
        duration_s: float | None,
        *,
        pricing_overrides: Mapping[str, dict[str, Any] | None] | None = None,
    ) -> CostEstimate:
        """Estimate worst-case Replicate Whisper L40S compute cost from `MODEL_PRICING` keyed by exact pinned version."""
        upper_bound_s = compute_upper_bound_seconds(duration_s)
        return estimate_model_cost(
            "replicate",
            self.model,
            quantity=upper_bound_s,
            expected_unit="compute_second",
            pricing_overrides=pricing_overrides,
        )

    def words(
        self,
        audio_path: str | Path,
        *,
        language: str | None = None,
        task: str = "transcribe",
        allowed_root: Path | None = None,
        timeout_s: float | None = None,
        on_prediction_created: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[Word]:
        self.last_prediction_id = None
        self.last_predict_time_s = None
        try:
            path = require_regular_file(
                audio_path,
                allowed_root=allowed_root,
                max_bytes=MAX_AUDIO_INPUT_BYTES,
                label="replicate whisper audio",
            )
        except PathGuardError as exc:
            raise ProviderError(f"replicate whisper: {exc}", retryable=False) from exc
        try:
            family = ingest.sniff_audio(path)
        except ingest.UploadRejected as exc:
            raise ProviderError(f"replicate whisper: invalid audio file: {exc}", retryable=False) from exc
        if not self._api_token and self._client is None:
            raise ProviderError("replicate whisper: VS_REPLICATE_API_TOKEN is not set", retryable=False)

        mime = {
            "wav": "audio/wav",
            "mp3": "audio/mpeg",
            "mov": "audio/mp4",
            "flac": "audio/flac",
            "ogg": "audio/ogg",
        }.get(family, _MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream"))
        audio_uri = f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"
        payload: dict[str, Any] = {
            "audio": audio_uri,
            "task": task,
            "timestamp": "word",
            "batch_size": self.batch_size,
        }
        norm_lang = _normalize_whisper_language(language)
        if norm_lang:
            payload["language"] = norm_lang

        def _on_created(pred: dict[str, Any]) -> None:
            pid = pred.get("id") if isinstance(pred, dict) else None
            if isinstance(pid, str) and pid.strip():
                self.last_prediction_id = pid.strip()
            if on_prediction_created is not None:
                on_prediction_created(pred)

        def _on_completed(pred: dict[str, Any]) -> None:
            if not isinstance(pred, dict):
                return
            pid = pred.get("id")
            if isinstance(pid, str) and pid.strip():
                self.last_prediction_id = pid.strip()
            metrics = pred.get("metrics")
            if isinstance(metrics, dict):
                pt = metrics.get("predict_time")
                if isinstance(pt, (int, float)) and not isinstance(pt, bool) and math.isfinite(pt) and pt >= 0:
                    self.last_predict_time_s = float(pt)

        owns = self._client is None
        effective_timeout = float(timeout_s) if (timeout_s is not None and timeout_s > 0) else MAX_COMPUTE_UPPER_BOUND_S
        client = self._client or ReplicateClient(self._api_token, timeout_s=effective_timeout)
        try:
            output = client.run(
                self.model,
                payload,
                on_prediction_created=_on_created,
                on_prediction_completed=_on_completed,
            )
        finally:
            if owns:
                client.close()

        if isinstance(output, dict) and isinstance(output.get("language"), str):
            self.language = output["language"]
        else:
            self.language = language
        return parse_replicate_whisper_output(output)
