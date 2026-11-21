"""Configurable ASR & speaker diarization for Clip Bot.

Supports:
  - Deepgram Nova-3 REST API (`/v1/listen?model=nova-3&smart_format=true&punctuate=true&diarize=true&utterances=true`)
  - Local `faster-whisper` with `word_timestamps=True` + pure-Python acoustic pitch/energy diarization
  - Verbatim SRT subtitle parsing when pre-timed captions are supplied
"""

from __future__ import annotations

import array
import http.client
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import wave
from collections.abc import Sequence
from pathlib import Path

from .models import ASRProviderName, TranscriptResult, WordToken
from .netguard import (
    SSRFError,
    request_bytes,
    sanitize_error_message,
    validate_and_pin_url,
    validate_local_media_path,
)

DEEPGRAM_LISTEN_URL = "https://api.deepgram.com/v1/listen"
SAMPLE_RATE = 16_000
MAX_DEEPGRAM_UPLOAD_BYTES = 500 * 1024 * 1024
MAX_DEEPGRAM_RESPONSE_BYTES = 50 * 1024 * 1024

_SRT_TS_RE = re.compile(
    r"^(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})$"
)
_ASS_TAG_RE = re.compile(r"\{\\[^}]+\}")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_STAGE_CUE_RE = re.compile(
    r"^(?:\[(?:[^\[\]]{1,40}\b)?(?:music|applause|laughter|laughing|silence|inaudible|cheering|crosstalk|noise|sound|sfx)(?:\b[^\[\]]{0,40})?\]|\((?:[^()]{1,40}\b)?(?:music|applause|laughter|laughing|silence|inaudible|cheering|crosstalk|noise|sound|sfx)(?:\b[^()]{0,40})?\))$",
    re.IGNORECASE,
)
_COVER_ART_CODECS = frozenset({"mjpeg", "png", "bmp", "webp", "gif", "tiff"})

_WHISPER_MODEL_CACHE: dict[tuple[str, str, str], object] = {}
_WHISPER_CACHE_LOCK = threading.Lock()


class ASRError(RuntimeError):
    """Raised when transcription or media probing fails."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _normalize_monotonic_words(words: Sequence[WordToken]) -> tuple[WordToken, ...]:
    """Ensure non-decreasing start_ms and end_ms with strict w.start_ms < w.end_ms."""
    out: list[WordToken] = []
    prev_start = 0
    prev_end = 0
    for w in words:
        s_ms = max(0, prev_start, int(w.start_ms))
        e_ms = max(s_ms + 1, prev_end, int(w.end_ms))
        out.append(WordToken(text=w.text, start_ms=s_ms, end_ms=e_ms, speaker=w.speaker))
        prev_start = s_ms
        prev_end = e_ms
    return tuple(out)


def probe_media(path: str | Path) -> dict:
    """Return duration_ms, width, height, fps, has_audio, has_video via ffprobe."""
    p = Path(path)
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(p),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise ASRError(f"ffprobe failed on {p.name}: {sanitize_error_message(proc.stderr)}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and int((s.get("disposition") or {}).get("attached_pic") or 0) != 1
            and str(s.get("codec_name") or "").lower() not in _COVER_ART_CODECS
        ),
        None,
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur_raw = (video or {}).get("duration") or (audio or {}).get("duration") or info.get("format", {}).get("duration")
    if dur_raw is None:
        raise ASRError(f"media has no duration: {p.name}")
    duration_ms = max(1, round(float(dur_raw) * 1000))
    fps = 30.0
    if video and video.get("r_frame_rate") and "/" in str(video["r_frame_rate"]):
        num, den = video["r_frame_rate"].split("/", 1)
        if float(den) > 0:
            fps = float(num) / float(den)
    return {
        "duration_ms": duration_ms,
        "width": int(video["width"]) if video else 0,
        "height": int(video["height"]) if video else 0,
        "fps": round(min(max(fps, 1.0), 60.0), 3),
        "has_video": video is not None,
        "has_audio": audio is not None,
    }


def extract_wav_16k(source_path: str | Path, out_wav: str | Path) -> Path:
    """Extract 16 kHz mono 16-bit PCM WAV for ASR and speaker pitch/energy diarization."""
    out = Path(out_wav)
    out.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-i",
            str(source_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-c:a",
            "pcm_s16le",
            str(out),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    if proc.returncode != 0:
        raise ASRError(f"ffmpeg audio extraction failed: {sanitize_error_message(proc.stderr[-800:])}")
    return out


def download_source_media(url: str, dest_dir: Path) -> tuple[Path, str]:
    """Download a full video/audio recording from YouTube or public HTTPS URL via yt-dlp."""
    validate_and_pin_url(url, allow_http=True, allow_loopback=False)
    dest_dir.mkdir(parents=True, exist_ok=True)
    meta_proc = subprocess.run(
        ["yt-dlp", "--no-playlist", "--socket-timeout", "30", "--dump-single-json", "--", url],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    title = url
    if meta_proc.returncode == 0 and meta_proc.stdout.strip():
        try:
            meta = json.loads(meta_proc.stdout.splitlines()[-1])
            if isinstance(meta, dict):
                title = str(meta.get("title") or url)[:200]
        except ValueError:
            pass
    out_template = str(dest_dir / "source.%(ext)s")
    dl = subprocess.run(
        [
            "yt-dlp",
            "--no-playlist",
            "--socket-timeout",
            "30",
            "--max-filesize",
            "2G",
            "-f",
            "bv*[height<=1080]+ba/b[height<=1080]/ba/b",
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
            "--",
            url,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    if dl.returncode != 0:
        raise ASRError(f"yt-dlp download failed: {sanitize_error_message(dl.stderr[-800:])}")
    candidates = sorted(
        (
            p
            for p in dest_dir.glob("source.*")
            if p.is_file() and p.suffix.lower() not in {".part", ".ytdl", ".json"}
        ),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not candidates:
        raise ASRError("yt-dlp finished without writing a media file")
    return candidates[0], title


# ---------- Acoustic pitch + energy diarizer (zero external deps, runs on 16kHz PCM WAV) ----------


def _estimate_window_pitch_and_energy(window: array.array) -> tuple[float | None, float] | None:
    """Estimate pitch (Hz or None if unvoiced) and RMS energy for a single audio window."""
    if len(window) < 640:
        return None
    sq_sum = sum(float(x) * float(x) for x in window)
    rms = math.sqrt(sq_sum / len(window))
    if rms < 120.0:
        return None
    step = 2
    sub = [float(window[i]) for i in range(0, len(window), step)]
    mean = sum(sub) / len(sub)
    sub = [v - mean for v in sub]
    denom = sum(v * v for v in sub)
    if denom <= 1e-6:
        return None
    best_lag, best_corr = 0, 0.0
    lo_lag, hi_lag = max(2, int(8000 / 360)), min(len(sub) // 2, int(8000 / 75))
    for lag in range(lo_lag, hi_lag + 1):
        num = sum(sub[i] * sub[i + lag] for i in range(len(sub) - lag))
        corr = num / denom
        if corr > best_corr:
            best_corr, best_lag = corr, lag
    f0 = (8000.0 / best_lag) if (best_lag > 0 and best_corr >= 0.35) else None
    return f0, rms


def _estimate_span_pitch_and_energy(samples: array.array, start_ms: int, end_ms: int) -> tuple[float, float] | None:
    """Multi-window voiced autocorrelation pitch estimate (log2 Hz) + log10 RMS energy for a speech span."""
    a = max(0, min(len(samples), (start_ms * SAMPLE_RATE) // 1000))
    b = max(a, min(len(samples), (end_ms * SAMPLE_RATE) // 1000))
    span_len = b - a
    if span_len < 640:  # <40 ms
        return None

    win_len = 4000  # 250 ms sub-windows
    if span_len <= 4800:
        windows = [samples[a:b]]
    else:
        n_win = min(15, max(2, (span_len - win_len) // 2000 + 1))
        max_offset = span_len - win_len
        windows = [
            samples[a + offset : a + offset + win_len]
            for offset in (round(i * max_offset / (n_win - 1)) for i in range(n_win))
        ]

    voiced: list[tuple[float, float]] = []
    unvoiced_rms: list[float] = []
    for win in windows:
        est = _estimate_window_pitch_and_energy(win)
        if est is None:
            continue
        f0, rms = est
        if f0 is not None:
            voiced.append((f0, rms))
        else:
            unvoiced_rms.append(rms)

    if voiced:
        max_voiced_rms = max(r for _, r in voiced)
        strong = [(f0, r) for f0, r in voiced if r >= max(120.0, 0.25 * max_voiced_rms)]
        chosen = strong or voiced
        f0_vals = sorted(f0 for f0, _ in chosen)
        rms_vals = sorted(r for _, r in chosen)
        mid = len(f0_vals) // 2
        f0_med = f0_vals[mid] if len(f0_vals) % 2 else 0.5 * (f0_vals[mid - 1] + f0_vals[mid])
        rms_med = rms_vals[mid] if len(rms_vals) % 2 else 0.5 * (rms_vals[mid - 1] + rms_vals[mid])
        return math.log2(max(f0_med, 50.0)), math.log10(max(rms_med, 1.0))

    if unvoiced_rms:
        unvoiced_rms.sort()
        mid = len(unvoiced_rms) // 2
        rms_med = unvoiced_rms[mid] if len(unvoiced_rms) % 2 else 0.5 * (unvoiced_rms[mid - 1] + unvoiced_rms[mid])
        return math.log2(160.0), math.log10(max(rms_med, 1.0))

    return None


def diarize_wav_16k(wav_path: Path, words: Sequence[WordToken], max_speakers: int = 4) -> list[int]:
    """Assign speaker IDs (0, 1, ...) to words by grouping continuous speech turns and clustering voice pitch."""
    if not words:
        return []
    try:
        with wave.open(str(wav_path), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            samples = array.array("h")
            samples.frombytes(raw)
    except (wave.Error, EOFError, OSError, ValueError):
        return [0] * len(words)

    spans: list[list[int]] = []
    for idx, w in enumerate(words):
        if spans:
            prev = words[spans[-1][-1]]
            gap = w.start_ms - prev.end_ms
            prev_dur = prev.end_ms - words[spans[-1][0]].start_ms
            sent_end = prev.text.rstrip("\"'”’)").endswith((".", "?", "!"))
            if gap <= 550 and not (sent_end and len(spans[-1]) >= 3 and prev_dur >= 1000):
                spans[-1].append(idx)
                continue
        spans.append([idx])

    feats = [_estimate_span_pitch_and_energy(samples, words[s[0]].start_ms, words[s[-1]].end_ms) for s in spans]
    usable = [i for i, f in enumerate(feats) if f is not None]
    if len(usable) < 2:
        return [0] * len(words)

    clusters: list[list[int]] = [[i] for i in usable]
    centers: list[tuple[float, float]] = [feats[i] for i in usable]  # type: ignore[misc]
    weights: list[int] = [max(1, words[spans[i][-1]].end_ms - words[spans[i][0]].start_ms) for i in usable]

    while len(clusters) > 1:
        best_d, pair = None, None
        for i in range(len(clusters)):
            for j in range(i + 1, len(clusters)):
                d = abs(centers[i][0] - centers[j][0]) * 4.5 + abs(centers[i][1] - centers[j][1]) * 0.5
                if best_d is None or d < best_d:
                    best_d, pair = d, (i, j)
        if best_d is not None and best_d > 1.75 and len(clusters) <= max_speakers:
            break
        assert pair is not None
        i, j = pair
        wi, wj = weights[i], weights[j]
        centers[i] = (
            (centers[i][0] * wi + centers[j][0] * wj) / (wi + wj),
            (centers[i][1] * wi + centers[j][1] * wj) / (wi + wj),
        )
        clusters[i].extend(clusters[j])
        weights[i] = wi + wj
        clusters.pop(j)
        centers.pop(j)
        weights.pop(j)

    span_owner = {span_i: c_idx for c_idx, members in enumerate(clusters) for span_i in members}
    raw_labels: list[int] = []
    for s_idx, span in enumerate(spans):
        raw_labels.extend([span_owner.get(s_idx, -1)] * len(span))

    order: dict[int, int] = {}
    out: list[int] = []
    last = 0
    for lbl in raw_labels:
        if lbl < 0:
            out.append(last)
        else:
            last = order.setdefault(lbl, len(order))
            out.append(last)
    return out


# ---------- Deepgram Nova-3 REST provider ----------


def parse_deepgram_response(payload: object, fallback_language: str = "en") -> TranscriptResult:
    """Parse Deepgram /v1/listen JSON into verbatim WordTokens + speaker count."""
    if not isinstance(payload, dict):
        raise ASRError("Deepgram response must be a JSON object")
    results = payload.get("results")
    if results is None:
        channels: object = []
    elif not isinstance(results, dict):
        raise ASRError("Deepgram response contained invalid results object")
    else:
        channels = results.get("channels")
        if channels is None:
            channels = []
        elif not isinstance(channels, list):
            raise ASRError("Deepgram response contained invalid channels list")
    if not channels:
        raise ASRError("Deepgram response contained no audio channels")
    ch0 = channels[0]
    if not isinstance(ch0, dict):
        raise ASRError("Deepgram response contained invalid channel entry")
    alternatives = ch0.get("alternatives")
    if alternatives is None or (isinstance(alternatives, list) and not alternatives):
        alt: dict = {}
    elif not isinstance(alternatives, list):
        raise ASRError("Deepgram response contained invalid alternatives list")
    else:
        first_alt = alternatives[0]
        if not isinstance(first_alt, dict):
            raise ASRError("Deepgram response contained invalid alternative entry")
        alt = first_alt
    detected_lang = str(ch0.get("detected_language") or fallback_language or "en")
    raw_words = alt.get("words")
    if raw_words is None:
        raw_words = []
    elif not isinstance(raw_words, list):
        raise ASRError("Deepgram response contained invalid words list")
    tokens: list[WordToken] = []
    prev_end_s = 0.0
    for item in raw_words:
        if not isinstance(item, dict):
            raise ASRError("Deepgram response contained invalid word entry")
        text = str(item.get("punctuated_word") or item.get("word") or "").strip()
        if not text:
            continue
        raw_start = item.get("start")
        try:
            start_s = prev_end_s if raw_start is None else float(raw_start)
            if not math.isfinite(start_s):
                raise ValueError("non-finite start")
            start_ms = max(0, round(start_s * 1000))
            raw_end = item.get("end")
            end_s = (start_ms / 1000.0 + 0.05) if raw_end is None else float(raw_end)
            if not math.isfinite(end_s):
                raise ValueError("non-finite end")
            end_ms = max(start_ms + 1, round(end_s * 1000))
            speaker = int(item.get("speaker", 0) or 0)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ASRError("Deepgram response contained invalid word timing or speaker") from exc
        prev_end_s = end_ms / 1000.0
        tokens.append(WordToken(text=text, start_ms=start_ms, end_ms=end_ms, speaker=speaker))

    remap: dict[int, int] = {}
    remapped = [
        WordToken(
            text=t.text,
            start_ms=t.start_ms,
            end_ms=t.end_ms,
            speaker=remap.setdefault(t.speaker, len(remap)),
        )
        for t in tokens
    ]
    normalized = _normalize_monotonic_words(remapped)
    return TranscriptResult(
        words=normalized,
        language=detected_lang,
        provider="deepgram:nova-3",
        speaker_count=max(1, len(remap)) if normalized else 0,
    )


def transcribe_deepgram(
    audio_path: Path,
    api_key: str | None = None,
    language: str | None = None,
    model: str = "nova-3",
    timeout_s: int = 300,
) -> TranscriptResult:
    """Call Deepgram /v1/listen with Nova-3, streaming file upload, bounded response, and 429/5xx retries."""
    key = (api_key or os.environ.get("DEEPGRAM_API_KEY") or os.environ.get("VS_DEEPGRAM_API_KEY") or "").strip()
    if not key:
        raise ASRError("DEEPGRAM_API_KEY is not set")

    size = audio_path.stat().st_size
    if size <= 0:
        raise ASRError("audio file is empty")
    if size > MAX_DEEPGRAM_UPLOAD_BYTES:
        raise ASRError("audio file exceeds maximum Deepgram upload size")

    params: dict[str, str] = {
        "model": model,
        "smart_format": "true",
        "punctuate": "true",
        "diarize": "true",
        "utterances": "true",
    }
    if language:
        params["language"] = language
    else:
        params["detect_language"] = "true"
    url = f"{DEEPGRAM_LISTEN_URL}?{urllib.parse.urlencode(params)}"

    try:
        resp = request_bytes(
            url,
            method="POST",
            headers={
                "Authorization": f"Token {key}",
                "Content-Type": "audio/wav",
                "Accept": "application/json",
            },
            body_path=audio_path,
            allow_http=False,
            allow_loopback=False,
            timeout_s=float(timeout_s),
            max_bytes=MAX_DEEPGRAM_RESPONSE_BYTES,
            max_retries=2,
        )
    except SSRFError as exc:
        raise ASRError(f"Deepgram URL rejected: {sanitize_error_message(exc)}") from exc
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        raise ASRError(f"Deepgram connection error: {sanitize_error_message(exc)}") from exc

    if not (200 <= resp.status < 300):
        detail = sanitize_error_message(resp.body.decode("utf-8", errors="replace")[:400])
        raise ASRError(f"Deepgram HTTP {resp.status}: {detail}", status_code=resp.status)

    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ASRError("Deepgram returned invalid JSON") from exc

    return parse_deepgram_response(payload, fallback_language=language or "en")


# ---------- Local faster-whisper provider ----------


def _is_wav_16k_mono(wav_path: Path) -> bool:
    try:
        with wave.open(str(wav_path), "rb") as wf:
            return (
                wf.getsampwidth() == 2
                and wf.getnchannels() == 1
                and wf.getframerate() == SAMPLE_RATE
            )
    except (wave.Error, EOFError, OSError):
        return False


def _load_wav_16k(wav_path: Path):
    """Read a 16-bit PCM WAV and resample to 16 kHz mono float32 for faster-whisper."""
    with wave.open(str(wav_path), "rb") as wf:
        sampwidth = wf.getsampwidth()
        if sampwidth != 2:
            raise ValueError(f"{wav_path.name}: expected 16-bit PCM")
        rate = wf.getframerate()
        channels = wf.getnchannels()
        if rate <= 0 or channels <= 0:
            raise ValueError(f"{wav_path.name}: invalid WAV header")
        raw = wf.readframes(wf.getnframes())

    frame_bytes = 2 * channels
    usable = len(raw) - (len(raw) % frame_bytes)
    if usable != len(raw):
        raw = raw[:usable]

    try:
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        samples = array.array("h")
        samples.frombytes(raw)
        if sys.byteorder != "little":
            samples.byteswap()
        if channels > 1:
            mono = [
                sum(samples[i + ch] for ch in range(channels)) / (channels * 32768.0)
                for i in range(0, len(samples), channels)
            ]
        else:
            mono = [s / 32768.0 for s in samples]
        if rate != SAMPLE_RATE and mono:
            n = max(1, round(len(mono) * SAMPLE_RATE / rate))
            if n == 1:
                mono = [mono[0]]
            else:
                last_idx = len(mono) - 1
                resampled: list[float] = []
                for k in range(n):
                    pos = k * last_idx / (n - 1)
                    lo = int(pos)
                    hi = min(last_idx, lo + 1)
                    frac = pos - lo
                    resampled.append(mono[lo] * (1.0 - frac) + mono[hi] * frac)
                mono = resampled
        return array.array("f", mono)

    pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1 and pcm.size:
        pcm = pcm.reshape(-1, channels).mean(axis=1).astype(np.float32)
    if rate != SAMPLE_RATE and pcm.size:
        n = max(1, round(pcm.size * SAMPLE_RATE / rate))
        pcm = np.interp(np.linspace(0, pcm.size - 1, n), np.arange(pcm.size), pcm).astype(np.float32)
    return pcm


def _get_whisper_model(model_size: str):
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    key = (model_size, "cpu", "int8")
    with _WHISPER_CACHE_LOCK:
        cached = _WHISPER_MODEL_CACHE.get(key)
        if cached is None:
            cached = WhisperModel(model_size, device="cpu", compute_type="int8")
            _WHISPER_MODEL_CACHE[key] = cached
        return cached


def transcribe_faster_whisper(
    wav_path: Path,
    language: str | None = None,
    model_size: str | None = None,
) -> TranscriptResult:
    """Transcribe locally with faster-whisper word_timestamps=True + acoustic speaker diarization."""
    try:
        import faster_whisper  # type: ignore[import-not-found]  # noqa: F401
    except ImportError as exc:
        raise ASRError(
            "faster-whisper is not installed in this Python environment; install `faster-whisper` or set DEEPGRAM_API_KEY"
        ) from exc

    wav_path = Path(wav_path)
    if not wav_path.is_file():
        raise ASRError(f"audio file not found: {wav_path.name}")
    if wav_path.stat().st_size <= 0:
        raise ASRError("audio file is empty")

    chosen = model_size or os.environ.get("CLIPBOT_WHISPER_MODEL", "base")
    model = _get_whisper_model(chosen)

    with tempfile.TemporaryDirectory(prefix="clipbot-fw-") as td:
        diarize_path = wav_path
        try:
            if not _is_wav_16k_mono(wav_path):
                raise ValueError(f"{wav_path.name}: expected 16 kHz mono 16-bit PCM WAV")
            audio = _load_wav_16k(wav_path)
        except (wave.Error, EOFError, ValueError):
            norm_wav = extract_wav_16k(wav_path, Path(td) / "whisper_16k.wav")
            audio = _load_wav_16k(norm_wav)
            diarize_path = norm_wav

        segments, info = model.transcribe(audio, language=language, word_timestamps=True, vad_filter=True)
        raw_tokens: list[WordToken] = []
        for seg in segments:
            for w in getattr(seg, "words", None) or []:
                txt = (w.word or "").strip()
                if not txt:
                    continue
                s_ms = max(0, round(float(w.start) * 1000))
                e_ms = max(s_ms + 1, round(float(w.end) * 1000))
                raw_tokens.append(WordToken(text=txt, start_ms=s_ms, end_ms=e_ms, speaker=0))
        mono_raw = _normalize_monotonic_words(raw_tokens)
        labels = diarize_wav_16k(diarize_path, mono_raw)

    tokens = tuple(
        WordToken(text=t.text, start_ms=t.start_ms, end_ms=t.end_ms, speaker=labels[i])
        for i, t in enumerate(mono_raw)
    )
    speaker_count = (max(labels) + 1) if labels else 0
    return TranscriptResult(
        words=tokens,
        language=getattr(info, "language", None) or language or "en",
        provider=f"faster-whisper:{chosen}",
        speaker_count=speaker_count,
    )


# ---------- Verbatim SRT parser ----------


def _srt_to_ms(h: str, m: str, s: str, ms: str) -> int:
    return int(h) * 3_600_000 + int(m) * 60_000 + int(s) * 1000 + int(ms.ljust(3, "0"))


def transcribe_from_srt(srt_text: str, wav_path: Path | None = None, language: str = "en") -> TranscriptResult:
    """Distribute cue times proportionally across verbatim SRT words (zero invented words)."""
    clean = srt_text.lstrip("\ufeff")
    blocks = re.split(r"\r?\n\s*\r?\n", clean)
    raw_tokens: list[WordToken] = []
    speaker_tag_re = re.compile(r"^\[?(?:Speaker\s+|SPEAKER_?)(\d+)\]?:\s*(.+)$", re.IGNORECASE)
    explicit_speakers = False
    prev_end_ms = 0

    for block in blocks:
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        if not lines:
            continue
        ts_idx = 0 if _SRT_TS_RE.match(lines[0]) else (1 if len(lines) > 1 and _SRT_TS_RE.match(lines[1]) else -1)
        if ts_idx < 0:
            continue
        match = _SRT_TS_RE.match(lines[ts_idx])
        assert match is not None
        start_ms = _srt_to_ms(*match.group(1, 2, 3, 4))
        end_ms = max(start_ms + 1, _srt_to_ms(*match.group(5, 6, 7, 8)))
        body = " ".join(lines[ts_idx + 1 :]).strip()
        body = _ASS_TAG_RE.sub("", body)
        body = _HTML_TAG_RE.sub("", body)
        body = " ".join(body.split()).strip()
        if not body:
            continue

        speaker = 0
        sp_match = speaker_tag_re.match(body)
        if sp_match:
            speaker = int(sp_match.group(1))
            body = sp_match.group(2).strip()
        if not body or _STAGE_CUE_RE.match(body):
            continue
        if sp_match:
            explicit_speakers = True
        words = [w for w in body.split() if w]
        if not words:
            continue

        cue_start = max(start_ms, prev_end_ms)
        cue_end = max(cue_start + len(words), end_ms)
        span_ms = cue_end - cue_start
        total_chars = max(1, sum(len(w) for w in words))
        used = 0
        cursor = cue_start
        for idx, w in enumerate(words):
            remaining = len(words) - idx - 1
            used += len(w)
            target_end = cue_start + (span_ms * used) // total_chars
            w_start = cursor
            w_end = max(w_start + 1, min(cue_end - remaining, target_end))
            raw_tokens.append(WordToken(text=w, start_ms=w_start, end_ms=w_end, speaker=speaker))
            cursor = w_end
        prev_end_ms = cursor

    if not explicit_speakers and wav_path and wav_path.is_file():
        labels = diarize_wav_16k(wav_path, raw_tokens)
        raw_tokens = [
            WordToken(text=t.text, start_ms=t.start_ms, end_ms=t.end_ms, speaker=labels[i])
            for i, t in enumerate(raw_tokens)
        ]

    remap: dict[int, int] = {}
    remapped = [
        WordToken(t.text, t.start_ms, t.end_ms, remap.setdefault(t.speaker, len(remap))) for t in raw_tokens
    ]
    tokens = _normalize_monotonic_words(remapped)
    return TranscriptResult(
        words=tokens,
        language=language,
        provider="srt",
        speaker_count=len(remap),
    )


def transcribe_media(
    media_path: str | Path,
    work_dir: Path,
    provider: ASRProviderName = "auto",
    language: str | None = None,
    srt_path: str | Path | None = None,
    deepgram_api_key: str | None = None,
    allowed_roots: Sequence[Path] | None = None,
) -> TranscriptResult:
    """Run the selected ASR provider (or auto: Deepgram Nova-3 -> faster-whisper -> sidecar SRT)."""
    validated_srt: Path | None = None
    if srt_path:
        validated_srt = validate_local_media_path(str(srt_path), allowed_roots=allowed_roots, kind="srt")

    wav = extract_wav_16k(media_path, work_dir / "audio_16k.wav")
    if validated_srt is not None:
        return transcribe_from_srt(validated_srt.read_text(encoding="utf-8"), wav_path=wav, language=language or "en")
    if provider == "srt":
        sidecar = Path(media_path).with_suffix(".srt")
        try:
            has_sidecar = sidecar.exists() or sidecar.is_symlink()
        except OSError as exc:
            raise ValueError("invalid srt path") from exc
        if has_sidecar:
            validated_sidecar = validate_local_media_path(str(sidecar), allowed_roots=allowed_roots, kind="srt")
            return transcribe_from_srt(validated_sidecar.read_text(encoding="utf-8"), wav_path=wav, language=language or "en")
        raise ASRError("SRT provider requested, but sidecar .srt file was not found")
    if provider == "deepgram":
        return transcribe_deepgram(wav, api_key=deepgram_api_key, language=language)
    if provider == "faster-whisper":
        return transcribe_faster_whisper(wav, language=language)

    has_dg = bool((deepgram_api_key or os.environ.get("DEEPGRAM_API_KEY") or os.environ.get("VS_DEEPGRAM_API_KEY") or "").strip())
    if has_dg:
        try:
            return transcribe_deepgram(wav, api_key=deepgram_api_key, language=language)
        except ASRError as exc:
            if exc.status_code is not None and 400 <= exc.status_code < 500 and exc.status_code != 429:
                raise
    return transcribe_faster_whisper(wav, language=language)
