"""Live per-scene narration TTS, Whisper word-timestamp ASR, and act-based music bed providers
for the Agentic Director production mode.

Reuses Video Studio's existing TTS/ASR provider stack and commercial license + CostBudget gates:
  - Narration TTS:
      * fal.ai `fal-ai/gemini-tts` (`gemini-2.5-pro-tts`, default paid endpoint) with dedicated
        `style_instructions` field (NEVER placed in spoken `prompt`/`text`, Fable steps 5 & 8).
      * Fish Audio (`video_studio.providers.fish_audio_tts.FishAudioTTS`, stock synthetic voice only).
      * Deepgram Aura (`video_studio.providers.deepgram_tts.DeepgramTTS`, stock Aura voices only).
      * Paid Google Gemini TTS (`gemini:gemini-2.5-pro-tts`) with separate `systemInstruction`.
  - Word-timestamp ASR:
      * fal.ai `fal-ai/whisper` (`chunk_level="word"`) with CostBudget metering + request IDs.
      * Existing local `video_studio.align.WhisperAligner` fallback when `faster-whisper` is installed.
  - Act-based Music Beds:
      * fal.ai `fal-ai/elevenlabs/music` (commercial license recorded, CostBudget metered).
      * Bundled CC0 1.0 music bed (`src/video_studio/assets/bundled_audio/music/ambient-pulse.m4a`)
        fallback so runs never ship unlicensed audio and degrade cleanly under budget/outage.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import os
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

from video_studio import proc
from video_studio.agentic_director.audio_qc import SAMPLE_RATE, synthesize_act_music_bed
from video_studio.agentic_director.models import CostLogEntry
from video_studio.agentic_director.providers import (
    VoicePolicyValidator,
    _reserve_and_settle,
    check_commercial_license,
)
from video_studio.config import Settings, get_settings
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.providers.budget import BudgetCapExceeded, CostBudget
from video_studio.providers.deepgram_tts import DEFAULT_MODEL as DEEPGRAM_DEFAULT_MODEL
from video_studio.providers.deepgram_tts import DeepgramTTS
from video_studio.providers.fish_audio_tts import MODELS as FISH_MODELS
from video_studio.providers.fish_audio_tts import FishAudioTTS, approved_fish_refs, approved_fish_voice

MusicMode = Literal["auto", "fal", "cc0", "off"]

FAL_RUN_BASE_URL = "https://fal.run"
GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
BUNDLED_CC0_MUSIC_PATH = (
    Path(__file__).resolve().parents[1] / "assets" / "bundled_audio" / "music" / "ambient-pulse.m4a"
)
MAX_AUDIO_DOWNLOAD_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class TTSResult:
    path: Path
    duration_s: float
    provider: str
    model: str
    voice_id: str
    provider_request_id: str
    commercial_license: str
    commercial_allowed: bool
    cost_usd: float


@dataclass(frozen=True)
class ASRResult:
    transcript_text: str
    word_timings: list[dict[str, Any]]
    provider: str
    model: str
    provider_request_id: str
    cost_usd: float


@dataclass(frozen=True)
class MusicBedResult:
    path: Path
    act_index: int
    mood: str
    provider: str
    model: str
    provider_request_id: str
    commercial_license: str
    commercial_allowed: bool
    cost_usd: float
    fallback_used: bool = False
    fallback_reason: str = ""
    prompt: str = ""


class LiveTTSProvider(Protocol):
    name: str
    model_id: str

    def synthesize_scene(
        self,
        text: str,
        *,
        voice_id: str,
        style_instructions: str,
        out_path: Path,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> TTSResult: ...


class LiveASRProvider(Protocol):
    name: str
    model_id: str

    def transcribe_words(
        self,
        wav_path: Path,
        *,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> ASRResult: ...


class ActMusicBedProvider(Protocol):
    name: str

    def generate_act_bed(
        self,
        act_index: int,
        mood: str,
        duration_s: float,
        out_path: Path,
        *,
        brief: str,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> MusicBedResult: ...


# ---------- Audio decoding & double-wrapped WAV defense (Fable step 5) ----------


def wav_duration_s(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        frames = wf.getnframes()
        if rate <= 0 or frames <= 0:
            raise ProviderError(f"WAV file {path.name} has zero duration", retryable=False)
        return round(frames / float(rate), 4)


def _unwrap_nested_wav(data: bytes) -> bytes:
    """Unwrap double-wrapped WAV responses (Fable step 5: prevents +4 dBTP header-as-PCM distortion)."""
    current = data
    for _ in range(3):
        if len(current) < 44 or current[:4] != b"RIFF" or current[8:12] != b"WAVE":
            break
        try:
            with wave.open(io.BytesIO(current), "rb") as wf:
                pcm = wf.readframes(wf.getnframes())
        except (wave.Error, EOFError):
            break
        if len(pcm) >= 44 and pcm[:4] == b"RIFF" and pcm[8:12] == b"WAVE":
            current = pcm
            continue
        break
    return current


def _parse_pcm_sample_rate(mime_type: str, default_rate: int = 24000) -> int:
    lower = (mime_type or "").lower()
    for part in lower.split(";"):
        part = part.strip()
        if part.startswith("rate="):
            val = part.split("=", 1)[1].strip()
            if val.isdigit():
                parsed = int(val)
                if 8000 <= parsed <= 96000:
                    return parsed
    return default_rate


def ensure_clean_pcm_wav(
    raw_bytes: bytes,
    out_path: Path,
    *,
    mime_type: str = "",
    default_sample_rate: int = 24000,
    channels: int = 1,
    timeout_s: float = 60.0,
) -> tuple[Path, float]:
    """Validate and write a clean 16-bit PCM WAV, unwrapping double-wrapped WAVs and transcoding non-WAV audio."""
    if not raw_bytes:
        raise ProviderError("TTS/audio provider returned empty audio payload", retryable=False)

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    mime_lower = (mime_type or "").lower()

    # Raw linear PCM (e.g. Gemini audio/L16;codec=pcm;rate=24000)
    if (mime_lower.startswith("audio/l16") or mime_lower.startswith("audio/pcm")) and raw_bytes[:4] != b"RIFF":
        rate = _parse_pcm_sample_rate(mime_lower, default_rate=default_sample_rate)
        pcm = raw_bytes if len(raw_bytes) % 2 == 0 else raw_bytes[:-1]
        if not pcm:
            raise ProviderError("TTS provider returned empty PCM audio", retryable=False)
        with wave.open(str(out_path), "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return out_path, wav_duration_s(out_path)

    # RIFF/WAVE payload (unwrap accidental nested WAV headers first)
    if len(raw_bytes) >= 44 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WAVE":
        cleaned = _unwrap_nested_wav(raw_bytes)
        try:
            with wave.open(io.BytesIO(cleaned), "rb") as wf:
                if wf.getsampwidth() == 2 and wf.getnframes() > 0 and wf.getframerate() > 0:
                    out_path.write_bytes(cleaned)
                    return out_path, wav_duration_s(out_path)
        except (wave.Error, EOFError):
            pass

    # Non-WAV (MP3, FLAC, M4A, OGG) or non-16-bit WAV -> decode cleanly with ffmpeg
    raw_tmp = out_path.with_name(f".{out_path.stem}.raw_in")
    try:
        raw_tmp.write_bytes(raw_bytes)
        res = proc.run_bounded(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(raw_tmp),
                "-vn",
                "-ac",
                str(channels),
                "-ar",
                str(default_sample_rate),
                "-c:a",
                "pcm_s16le",
                str(out_path),
            ],
            timeout=timeout_s,
            cpu_limit=True,
            text=True,
        )
        if res.returncode != 0 or not out_path.is_file():
            raise ProviderError(
                f"Failed to decode provider audio to PCM WAV: {res.stderr[-240:]}",
                retryable=False,
            )
    finally:
        raw_tmp.unlink(missing_ok=True)
    return out_path, wav_duration_s(out_path)


def _download_public_audio(client: httpx.Client, url: str) -> tuple[bytes, str]:
    netguard.require_public_https(url)
    try:
        dl = client.get(url)
    except httpx.HTTPError as exc:
        raise ProviderError(f"Audio download failed for {url}: {exc}", retryable=True) from exc
    if dl.status_code >= 400:
        raise ProviderError(
            f"Audio download HTTP {dl.status_code} for {url}",
            retryable=dl.status_code in (408, 429, 500, 502, 503, 504),
        )
    if len(dl.content) > MAX_AUDIO_DOWNLOAD_BYTES:
        raise ProviderError("Downloaded audio exceeds size cap", retryable=False)
    return dl.content, str(dl.headers.get("content-type") or "")


def _extract_fal_audio_bytes(data: dict[str, Any], client: httpx.Client) -> tuple[bytes, str]:
    """Extract audio bytes from fal response (`audio.url`, `audio_file.url`, `audio_url`, or `audio_base64`)."""
    if isinstance(data.get("audio_base64"), str) and data["audio_base64"].strip():
        return base64.b64decode(data["audio_base64"]), str(data.get("content_type") or "audio/wav")

    for key in ("audio", "audio_file"):
        obj = data.get(key)
        if isinstance(obj, dict):
            if isinstance(obj.get("data"), str) and obj["data"].strip():
                return base64.b64decode(obj["data"]), str(obj.get("content_type") or "audio/wav")
            if isinstance(obj.get("url"), str) and obj["url"].strip():
                raw, ctype = _download_public_audio(client, obj["url"].strip())
                return raw, str(obj.get("content_type") or ctype)

    if isinstance(data.get("audio_url"), str) and data["audio_url"].strip():
        return _download_public_audio(client, data["audio_url"].strip())

    raise ProviderError("fal audio response missing audio payload (audio.url / audio_base64)", retryable=False)


# ---------- Live TTS Providers (reuse existing provider layer) ----------


class FalGeminiTTSProvider:
    """Paid fal.ai Gemini 2.5 Pro TTS provider (`fal-ai/gemini-tts`) with dedicated `style_instructions` field.

    Never mixes `style_instructions` into the spoken `prompt` text (Fable steps 5 & 8).
    """

    name = "fal"
    ENDPOINT = "fal-ai/gemini-tts"

    def __init__(
        self,
        api_key: str,
        *,
        upstream_model: str = "gemini-2.5-pro-tts",
        http_client: httpx.Client | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.api_key = api_key
        self.upstream_model = upstream_model
        self.model_id = f"{self.ENDPOINT}:{upstream_model}"
        self._http = http_client
        self._timeout_s = timeout_s

    def synthesize_scene(
        self,
        text: str,
        *,
        voice_id: str,
        style_instructions: str,
        out_path: Path,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> TTSResult:
        VoicePolicyValidator.validate_voice(voice_id)
        spoken_text = (text or "").strip()
        if not spoken_text:
            raise ProviderError("fal gemini-tts: refusing to synthesize empty narration", retryable=False)
        lic = check_commercial_license(self.name, self.ENDPOINT)
        est_usd = round(max(0.005, (len(spoken_text) / 1000.0) * lic.estimated_usd), 6)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=self._timeout_s)
            close_after = self._http is None
            try:
                payload: dict[str, Any] = {
                    "prompt": spoken_text,
                    "voice": voice_id,
                    "model": self.upstream_model,
                }
                clean_style = (style_instructions or "").strip()
                if clean_style:
                    # Dedicated field ONLY — never concatenated into spoken `prompt`.
                    payload["style_instructions"] = clean_style
                resp = client.post(
                    f"{FAL_RUN_BASE_URL}/{self.ENDPOINT}",
                    headers={
                        "Authorization": f"Key {self.api_key}",
                        "Idempotency-Key": idempotency_key,
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"fal gemini-tts HTTP {resp.status_code}: {resp.text[:200]}",
                        retryable=resp.status_code in (408, 429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(
                    resp.headers.get("x-fal-request-id") or data.get("request_id") or f"faltts_{uuid.uuid4().hex[:12]}"
                )
                actual_usd = float(data.get("cost_usd", est_usd))
                raw_audio, mime = _extract_fal_audio_bytes(data, client)
                cleaned_path, _ = ensure_clean_pcm_wav(raw_audio, out_path, mime_type=mime)
                return req_id, actual_usd, cleaned_path
            except httpx.HTTPError as exc:
                raise ProviderError(f"fal gemini-tts transport error: {exc}", retryable=True) from exc
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.ENDPOINT,
            operation="director_tts",
            estimated_usd=est_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return TTSResult(
            path=path,
            duration_s=wav_duration_s(path),
            provider=self.name,
            model=self.model_id,
            voice_id=voice_id,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
        )


class FishAudioDirectorTTSProvider:
    """Reuses `video_studio.providers.fish_audio_tts.FishAudioTTS` with stock-synthetic voice enforcement
    and CostBudget metering. Never injects `style_instructions` into spoken `text`.
    """

    name = "fish_audio"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "s2-pro",
        http_client: httpx.Client | None = None,
        settings: Settings | None = None,
        tenant_id: object | None = None,
    ) -> None:
        if model not in FISH_MODELS:
            raise ProviderError(f"fish_audio: unsupported TTS model {model!r}", retryable=False)
        self.api_key = api_key
        self.model = model
        self.model_id = f"fish_audio:{model}"
        self._http = http_client
        self._settings = settings or get_settings()
        self._tenant_id = tenant_id

    def synthesize_scene(
        self,
        text: str,
        *,
        voice_id: str,
        style_instructions: str,
        out_path: Path,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> TTSResult:
        del style_instructions  # Fish Speak v1 speaks `text` verbatim — never inject style prompts into `text`.
        VoicePolicyValidator.validate_voice(
            voice_id, self.model_id, approved_fish_refs(self._settings, self._tenant_id)
        )
        spoken_text = (text or "").strip()
        if not spoken_text:
            raise ProviderError("fish_audio: refusing to synthesize empty narration", retryable=False)
        lic = check_commercial_license(self.name, self.model)
        est_usd = round((len(spoken_text) / 1000.0) * lic.estimated_usd, 6)
        if lic.estimated_usd > 0:
            est_usd = max(0.001, est_usd)

        fish_voice = approved_fish_voice(
            self._settings, None if voice_id == "fish-default" else voice_id, self._tenant_id
        )

        def _call() -> tuple[str, float, Path]:
            adapter = FishAudioTTS(
                self.api_key,
                voice=fish_voice,
                model=self.model,
                client=self._http,
            )
            written = adapter.synthesize(spoken_text, out_path)
            req_id = f"fish_{uuid.uuid4().hex[:12]}"
            return req_id, est_usd, written

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model,
            operation="director_tts",
            estimated_usd=est_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return TTSResult(
            path=path,
            duration_s=wav_duration_s(path),
            provider=self.name,
            model=self.model_id,
            voice_id=voice_id,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
        )


class DeepgramDirectorTTSProvider:
    """Reuses `video_studio.providers.deepgram_tts.DeepgramTTS` with stock Aura voice enforcement
    and CostBudget metering. Never injects `style_instructions` into spoken `text`.
    """

    name = "deepgram"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEEPGRAM_DEFAULT_MODEL,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.model_id = f"deepgram:{model}"
        self._http = http_client

    def synthesize_scene(
        self,
        text: str,
        *,
        voice_id: str,
        style_instructions: str,
        out_path: Path,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> TTSResult:
        del style_instructions  # Deepgram /v1/speak reads `text` verbatim — never inject style prompts into `text`.
        VoicePolicyValidator.validate_voice(voice_id)
        spoken_text = (text or "").strip()
        if not spoken_text:
            raise ProviderError("deepgram: refusing to synthesize empty narration", retryable=False)
        aura_model = voice_id if voice_id.startswith("aura") else self.model
        lic = check_commercial_license(self.name, aura_model)
        est_usd = round(max(0.002, (len(spoken_text) / 1000.0) * lic.estimated_usd), 6)

        def _call() -> tuple[str, float, Path]:
            adapter = DeepgramTTS(self.api_key, model=aura_model, client=self._http)
            written = adapter.synthesize(spoken_text, out_path)
            req_id = f"dg_{uuid.uuid4().hex[:12]}"
            return req_id, est_usd, written

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=aura_model,
            operation="director_tts",
            estimated_usd=est_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return TTSResult(
            path=path,
            duration_s=wav_duration_s(path),
            provider=self.name,
            model=f"deepgram:{aura_model}",
            voice_id=voice_id,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
        )


class GeminiDirectTTSProvider:
    """Paid Google Gemini TTS provider (`gemini:gemini-2.5-pro-tts`).

    Passes `style_instructions` via `systemInstruction` ONLY — NEVER inside spoken `contents` text.
    """

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "gemini-2.5-pro-tts",
        http_client: httpx.Client | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.model_id = f"gemini:{model}"
        self._http = http_client
        self._timeout_s = timeout_s

    def synthesize_scene(
        self,
        text: str,
        *,
        voice_id: str,
        style_instructions: str,
        out_path: Path,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> TTSResult:
        VoicePolicyValidator.validate_voice(voice_id)
        spoken_text = (text or "").strip()
        if not spoken_text:
            raise ProviderError("gemini tts: refusing to synthesize empty narration", retryable=False)
        lic = check_commercial_license(self.name, self.model)
        est_usd = round(max(0.005, (len(spoken_text) / 1000.0) * lic.estimated_usd), 6)

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=self._timeout_s)
            close_after = self._http is None
            try:
                body: dict[str, Any] = {
                    "contents": [{"parts": [{"text": spoken_text}]}],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {"voiceName": voice_id},
                            }
                        },
                    },
                }
                clean_style = (style_instructions or "").strip()
                if clean_style:
                    body["systemInstruction"] = {"parts": [{"text": clean_style}]}
                resp = client.post(
                    f"{GEMINI_API_BASE_URL}/models/{self.model}:generateContent",
                    headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                    json=body,
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"Gemini TTS HTTP {resp.status_code}: {resp.text[:200]}",
                        retryable=resp.status_code in (408, 429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(data.get("responseId") or f"gemtts_{uuid.uuid4().hex[:12]}")
                b64_data = ""
                mime_type = "audio/L16;codec=pcm;rate=24000"
                for cand in data.get("candidates") or []:
                    for part in (cand.get("content") or {}).get("parts") or []:
                        inline = part.get("inlineData") or {}
                        if inline.get("data"):
                            b64_data = str(inline["data"])
                            mime_type = str(inline.get("mimeType") or mime_type)
                            break
                    if b64_data:
                        break
                if not b64_data:
                    raise ProviderError("Gemini TTS response missing audio inlineData", retryable=False)
                raw_audio = base64.b64decode(b64_data)
                cleaned_path, _ = ensure_clean_pcm_wav(raw_audio, out_path, mime_type=mime_type)
                return req_id, est_usd, cleaned_path
            except httpx.HTTPError as exc:
                raise ProviderError(f"Gemini TTS transport error: {exc}", retryable=True) from exc
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model,
            operation="director_tts",
            estimated_usd=est_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return TTSResult(
            path=path,
            duration_s=wav_duration_s(path),
            provider=self.name,
            model=self.model_id,
            voice_id=voice_id,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
        )


def resolve_live_tts_provider(
    settings: Settings,
    *,
    voice_model: str,
    voice_id: str,
    http_client: httpx.Client | None = None,
    offline_fixture: bool = False,
    tenant_id: object | None = None,
) -> LiveTTSProvider | None:
    """Resolve the live TTS provider for `voice_model` (paid fal Gemini TTS default; returns None in offline mode)."""
    if offline_fixture:
        return None
    normalized = VoicePolicyValidator.normalize_voice_model(voice_model)
    lower = normalized.lower()

    if lower.startswith("fish_audio:") or lower.startswith("fish:") or lower in ("fish", "fish_audio"):
        key = settings.fish_api_key.strip() or os.environ.get("VS_FISH_API_KEY", "").strip()
        if not key:
            return None
        sub = normalized.split(":", 1)[1].strip() if ":" in normalized else "s2-pro"
        return FishAudioDirectorTTSProvider(
            key, model=sub or "s2-pro", http_client=http_client, settings=settings, tenant_id=tenant_id
        )

    if lower.startswith("deepgram:") or lower == "deepgram":
        key = settings.deepgram_api_key.strip() or os.environ.get("VS_DEEPGRAM_API_KEY", "").strip()
        if not key:
            return None
        sub = normalized.split(":", 1)[1].strip() if ":" in normalized else ""
        aura_model = sub or (voice_id if voice_id.startswith("aura") else DEEPGRAM_DEFAULT_MODEL)
        return DeepgramDirectorTTSProvider(key, model=aura_model, http_client=http_client)

    if lower.startswith("gemini:"):
        key = settings.gemini_api_key.strip() or os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            return None
        sub = normalized.split(":", 1)[1].strip() or "gemini-2.5-pro-tts"
        return GeminiDirectTTSProvider(key, model=sub, http_client=http_client)

    # Default: paid fal-ai/gemini-tts (Fable ops lesson j: avoids free-tier 10 req/day quota)
    fal_key = settings.fal_api_key.strip() or os.environ.get("FAL_KEY", "").strip()
    if not fal_key:
        return None
    upstream = normalized.split(":", 1)[1].strip() if ":" in normalized else "gemini-2.5-pro-tts"
    return FalGeminiTTSProvider(fal_key, upstream_model=upstream or "gemini-2.5-pro-tts", http_client=http_client)


# ---------- Live Whisper ASR Word-Timestamp Providers ----------


def _parse_whisper_word_timings(data: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract `(transcript_text, word_timings)` from fal-ai/whisper `chunks` or `words` payloads."""
    timings: list[dict[str, Any]] = []
    chunks = data.get("chunks")
    if isinstance(chunks, list):
        for chunk in chunks:
            if not isinstance(chunk, dict):
                continue
            word = str(chunk.get("text") or chunk.get("word") or "").strip()
            if not word:
                continue
            ts = chunk.get("timestamp")
            if isinstance(ts, (list, tuple)) and len(ts) >= 2:
                start_s = float(ts[0] or 0.0)
                end_s = float(ts[1] if ts[1] is not None else start_s + 0.1)
            else:
                start_s = float(chunk.get("start") or chunk.get("start_s") or 0.0)
                end_s = float(chunk.get("end") or chunk.get("end_s") or (start_s + 0.1))
            end_s = max(start_s + 0.01, end_s)
            timings.append({"word": word, "start_s": round(start_s, 4), "end_s": round(end_s, 4)})
    if not timings and isinstance(data.get("words"), list):
        for item in data["words"]:
            if not isinstance(item, dict):
                continue
            word = str(item.get("word") or item.get("text") or "").strip()
            if not word:
                continue
            start_s = float(item.get("start") or item.get("start_s") or 0.0)
            end_s = max(start_s + 0.01, float(item.get("end") or item.get("end_s") or (start_s + 0.1)))
            timings.append({"word": word, "start_s": round(start_s, 4), "end_s": round(end_s, 4)})

    text = str(data.get("text") or "").strip()
    if not text and timings:
        text = " ".join(w["word"] for w in timings)
    return text, timings


class FalWhisperASRProvider:
    """Word-level Whisper transcription via paid fal.ai `fal-ai/whisper` with CostBudget metering."""

    name = "fal"
    model_id = "fal-ai/whisper"

    def __init__(
        self,
        api_key: str,
        *,
        http_client: httpx.Client | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        self.api_key = api_key
        self._http = http_client
        self._timeout_s = timeout_s

    def transcribe_words(
        self,
        wav_path: Path,
        *,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> ASRResult:
        lic = check_commercial_license(self.name, self.model_id)
        audio_b64 = base64.b64encode(Path(wav_path).read_bytes()).decode("ascii")
        data_uri = f"data:audio/wav;base64,{audio_b64}"
        holder: dict[str, Any] = {}

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=self._timeout_s)
            close_after = self._http is None
            try:
                resp = client.post(
                    f"{FAL_RUN_BASE_URL}/{self.model_id}",
                    headers={
                        "Authorization": f"Key {self.api_key}",
                        "Idempotency-Key": idempotency_key,
                        "Content-Type": "application/json",
                    },
                    json={
                        "audio_url": data_uri,
                        "task": "transcribe",
                        "chunk_level": "word",
                        "version": "3",
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"fal whisper HTTP {resp.status_code}: {resp.text[:200]}",
                        retryable=resp.status_code in (408, 429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(
                    resp.headers.get("x-fal-request-id") or data.get("request_id") or f"falasr_{uuid.uuid4().hex[:12]}"
                )
                actual_usd = float(data.get("cost_usd", lic.estimated_usd))
                text, timings = _parse_whisper_word_timings(data)
                holder["text"] = text
                holder["timings"] = timings
                return req_id, actual_usd, Path(wav_path)
            except httpx.HTTPError as exc:
                raise ProviderError(f"fal whisper transport error: {exc}", retryable=True) from exc
            finally:
                if close_after:
                    client.close()

        req_id, actual_usd, _ = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model_id,
            operation="director_asr",
            estimated_usd=lic.estimated_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return ASRResult(
            transcript_text=str(holder.get("text") or ""),
            word_timings=list(holder.get("timings") or []),
            provider=self.name,
            model=self.model_id,
            provider_request_id=req_id,
            cost_usd=actual_usd,
        )


class LocalWhisperASRProvider:
    """Reuses Video Studio's existing local `video_studio.align.WhisperAligner` (zero API spend)."""

    name = "faster_whisper"
    model_id = "faster-whisper:small"

    def __init__(self, aligner: Any | None = None) -> None:
        self._aligner = aligner

    def transcribe_words(
        self,
        wav_path: Path,
        *,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> ASRResult:
        del budget, cost_log
        from video_studio.align import WhisperAligner

        aligner = self._aligner or WhisperAligner()
        words = aligner.words(wav_path, language="en")
        timings = [
            {
                "word": w.text,
                "start_s": round(w.start_ms / 1000.0, 4),
                "end_s": round(w.end_ms / 1000.0, 4),
            }
            for w in words
        ]
        transcript_text = " ".join(w["word"] for w in timings)
        return ASRResult(
            transcript_text=transcript_text,
            word_timings=timings,
            provider=self.name,
            model=self.model_id,
            provider_request_id=f"local_asr_{idempotency_key[-12:]}",
            cost_usd=0.0,
        )


def resolve_live_asr_provider(
    settings: Settings,
    *,
    http_client: httpx.Client | None = None,
    offline_fixture: bool = False,
) -> LiveASRProvider | None:
    """Resolve live Whisper ASR (`fal-ai/whisper` when FAL_KEY is set, else local `WhisperAligner` if installed)."""
    if offline_fixture:
        return None
    fal_key = settings.fal_api_key.strip() or os.environ.get("FAL_KEY", "").strip()
    if fal_key:
        return FalWhisperASRProvider(fal_key, http_client=http_client)
    if importlib.util.find_spec("faster_whisper") is not None:
        return LocalWhisperASRProvider()
    return None


# ---------- Live Act-Based Music Bed Providers (fal elevenlabs/music + CC0 fallback) ----------


def _prepare_music_bed_wav(
    src_path: Path,
    out_path: Path,
    *,
    duration_s: float,
    loop: bool = False,
    act_index: int = 1,
    timeout_s: float = 90.0,
) -> Path:
    """Decode, loop/trim, fade, and conform a music bed to 48 kHz stereo PCM WAV."""
    dur = max(1.0, float(duration_s))
    fade_out_start = max(0.0, dur - 0.5)
    # Subtle act-specific spectral coloring when looping a shared CC0 bed so acts remain tonally distinct.
    eq_by_act = {
        1: "equalizer=f=320:t=q:w=1.2:g=1.5",
        2: "equalizer=f=1200:t=q:w=1.2:g=1.5",
        3: "equalizer=f=220:t=q:w=1.0:g=2.0",
    }
    af_parts = [f"afade=t=in:st=0:d=0.35,afade=t=out:st={fade_out_start:.3f}:d=0.5"]
    if loop:
        af_parts.insert(0, eq_by_act.get(act_index, eq_by_act[((act_index - 1) % 3) + 1]))
    cmd = ["ffmpeg", "-y"]
    if loop:
        cmd.extend(["-stream_loop", "-1"])
    cmd.extend(
        [
            "-i",
            str(src_path),
            "-vn",
            "-t",
            f"{dur:.3f}",
            "-af",
            ",".join(af_parts),
            "-ar",
            str(SAMPLE_RATE),
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(out_path),
        ]
    )
    res = proc.run_bounded(cmd, timeout=timeout_s, cpu_limit=True, text=True)
    if res.returncode != 0 or not out_path.is_file():
        raise ProviderError(f"Music bed ffmpeg conversion failed: {res.stderr[-240:]}", retryable=False)
    return out_path


class FalElevenLabsMusicProvider:
    """Act-based instrumental music beds via paid fal.ai `fal-ai/elevenlabs/music` (Fable step 10)."""

    name = "fal"
    model_id = "fal-ai/elevenlabs/music"

    def __init__(
        self,
        api_key: str,
        *,
        http_client: httpx.Client | None = None,
        timeout_s: float = 180.0,
    ) -> None:
        self.api_key = api_key
        self._http = http_client
        self._timeout_s = timeout_s

    def generate_act_bed(
        self,
        act_index: int,
        mood: str,
        duration_s: float,
        out_path: Path,
        *,
        brief: str,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> MusicBedResult:
        lic = check_commercial_license(self.name, self.model_id)
        clamped_dur = max(5.0, min(240.0, float(duration_s)))
        est_usd = round((clamped_dur / 60.0) * lic.estimated_usd, 6)
        topic_hint = (brief or "").strip()[:120]
        prompt = (
            f"Instrumental documentary underscore for Act {act_index}, mood: {mood}. "
            f"Topic context: {topic_hint}. Strictly instrumental, no vocals, no lyrics, "
            "clean unobtrusive pulse designed to sit cleanly under voiceover."
        )

        def _call() -> tuple[str, float, Path]:
            client = self._http or httpx.Client(timeout=self._timeout_s)
            close_after = self._http is None
            raw_tmp = out_path.with_name(f".{out_path.stem}.fal_music_raw")
            try:
                resp = client.post(
                    f"{FAL_RUN_BASE_URL}/{self.model_id}",
                    headers={
                        "Authorization": f"Key {self.api_key}",
                        "Idempotency-Key": idempotency_key,
                        "Content-Type": "application/json",
                    },
                    json={
                        "prompt": prompt,
                        "music_length_ms": int(round(clamped_dur * 1000)),
                        "force_instrumental": True,
                    },
                )
                if resp.status_code >= 400:
                    raise ProviderError(
                        f"fal elevenlabs/music HTTP {resp.status_code}: {resp.text[:200]}",
                        retryable=resp.status_code in (408, 429, 500, 502, 503, 504),
                    )
                data = resp.json()
                req_id = str(
                    resp.headers.get("x-fal-request-id") or data.get("request_id") or f"falmus_{uuid.uuid4().hex[:12]}"
                )
                actual_usd = float(data.get("cost_usd", est_usd))
                raw_audio, _ = _extract_fal_audio_bytes(data, client)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                raw_tmp.write_bytes(raw_audio)
                _prepare_music_bed_wav(raw_tmp, out_path, duration_s=duration_s, loop=False, act_index=act_index)
                return req_id, actual_usd, out_path
            except httpx.HTTPError as exc:
                raise ProviderError(f"fal elevenlabs/music transport error: {exc}", retryable=True) from exc
            finally:
                raw_tmp.unlink(missing_ok=True)
                if close_after:
                    client.close()

        req_id, actual_usd, path = _reserve_and_settle(
            budget,
            provider=self.name,
            model=self.model_id,
            operation="director_music",
            estimated_usd=est_usd,
            idempotency_key=idempotency_key,
            license_rec=lic,
            cost_log=cost_log,
            execute=_call,
        )
        return MusicBedResult(
            path=path,
            act_index=act_index,
            mood=mood,
            provider=self.name,
            model=self.model_id,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=actual_usd,
            fallback_used=False,
            prompt=prompt,
        )


class CC0BundledMusicBedProvider:
    """Bundled CC0 1.0 music bed fallback (`assets/bundled_audio/music/ambient-pulse.m4a`, $0.00 spend)."""

    name = "cc0"

    def __init__(self, cc0_asset_path: Path | None = None) -> None:
        self._asset_path = Path(cc0_asset_path) if cc0_asset_path is not None else BUNDLED_CC0_MUSIC_PATH

    def generate_act_bed(
        self,
        act_index: int,
        mood: str,
        duration_s: float,
        out_path: Path,
        *,
        brief: str,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> MusicBedResult:
        del brief, budget
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if self._asset_path.is_file():
            model = "bundled-ambient-pulse"
            lic = check_commercial_license("cc0", model)
            _prepare_music_bed_wav(self._asset_path, out_path, duration_s=duration_s, loop=True, act_index=act_index)
        else:
            model = "procedural-act-bed"
            lic = check_commercial_license("cc0", model)
            synthesize_act_music_bed(act_index, mood, duration_s, out_path)

        req_id = f"cc0_act{act_index}_{idempotency_key[-8:]}"
        cost_log.append(
            CostLogEntry(
                provider="cc0",
                model=model,
                operation="director_music_cc0",
                estimated_usd=0.0,
                settled_usd=0.0,
                provider_request_id=req_id,
                commercial_license=lic.license_name,
                commercial_allowed=lic.commercial_allowed,
                status="settled",
                notes=f"CC0 1.0 act {act_index} bed ({mood})",
            )
        )
        return MusicBedResult(
            path=out_path,
            act_index=act_index,
            mood=mood,
            provider="cc0",
            model=model,
            provider_request_id=req_id,
            commercial_license=lic.license_name,
            commercial_allowed=lic.commercial_allowed,
            cost_usd=0.0,
            fallback_used=False,
        )


class FallbackActMusicProvider:
    """Runs primary paid fal ElevenLabs Music provider, falling back cleanly to the CC0 bundled bed on error/budget."""

    name = "fal_with_cc0_fallback"

    def __init__(
        self,
        primary: ActMusicBedProvider,
        fallback: ActMusicBedProvider,
        *,
        allow_fallback: bool = True,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._allow_fallback = allow_fallback

    def generate_act_bed(
        self,
        act_index: int,
        mood: str,
        duration_s: float,
        out_path: Path,
        *,
        brief: str,
        budget: CostBudget | None,
        cost_log: list[CostLogEntry],
        idempotency_key: str,
    ) -> MusicBedResult:
        try:
            return self._primary.generate_act_bed(
                act_index,
                mood,
                duration_s,
                out_path,
                brief=brief,
                budget=budget,
                cost_log=cost_log,
                idempotency_key=idempotency_key,
            )
        except (BudgetCapExceeded, ProviderError) as exc:
            if not self._allow_fallback:
                raise
            fb = self._fallback.generate_act_bed(
                act_index,
                mood,
                duration_s,
                out_path,
                brief=brief,
                budget=budget,
                cost_log=cost_log,
                idempotency_key=f"{idempotency_key}:cc0",
            )
            return MusicBedResult(
                path=fb.path,
                act_index=fb.act_index,
                mood=fb.mood,
                provider=fb.provider,
                model=fb.model,
                provider_request_id=fb.provider_request_id,
                commercial_license=fb.commercial_license,
                commercial_allowed=fb.commercial_allowed,
                cost_usd=fb.cost_usd,
                fallback_used=True,
                fallback_reason=f"{type(exc).__name__}: {exc}",
            )


def resolve_live_music_provider(
    settings: Settings,
    *,
    music_mode: MusicMode = "auto",
    http_client: httpx.Client | None = None,
    offline_fixture: bool = False,
) -> ActMusicBedProvider | None:
    """Resolve act-based music provider according to `music_mode` (`auto`, `fal`, `cc0`, `off`).

    Returns `None` in offline fixture mode (preserving deterministic synthesis) or when `music_mode="off"`.
    """
    if music_mode == "off":
        return None
    if offline_fixture and music_mode == "auto":
        return None
    if music_mode == "cc0":
        return CC0BundledMusicBedProvider()

    fal_key = settings.fal_api_key.strip() or os.environ.get("FAL_KEY", "").strip()
    if music_mode == "fal":
        if not fal_key:
            raise ProviderError(
                "music_mode='fal' requires FAL_KEY or VS_FAL_API_KEY (or use --music cc0 / --music auto).",
                retryable=False,
            )
        return FalElevenLabsMusicProvider(fal_key, http_client=http_client)

    # music_mode == "auto" in live mode
    cc0 = CC0BundledMusicBedProvider()
    if fal_key:
        return FallbackActMusicProvider(
            FalElevenLabsMusicProvider(fal_key, http_client=http_client),
            cc0,
            allow_fallback=True,
        )
    return cc0
