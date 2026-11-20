"""Configurable ASR & speaker diarization for Clip Bot.

Supports:
  - Deepgram Nova-3 REST API (`/v1/listen?model=nova-3&smart_format=true&punctuate=true&diarize=true&utterances=true`)
  - Local `faster-whisper` with `word_timestamps=True` + pure-Python acoustic pitch/energy diarization
  - Verbatim SRT subtitle parsing when pre-timed captions are supplied
"""

from __future__ import annotations

import array
import json
import math
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections.abc import Sequence
from pathlib import Path

from .models import ASRProviderName, TranscriptResult, WordToken

DEEPGRAM_LISTEN_URL = "https://api.deepgram.com/v1/listen"
SAMPLE_RATE = 16_000
_SRT_TS_RE = re.compile(
    r"^(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,3}):(\d{2}):(\d{2})[,.](\d{1,3})$"
)


class ASRError(RuntimeError):
    """Raised when transcription or media probing fails."""


def probe_media(path: str | Path) -> dict:
    """Return duration_ms, width, height, fps, has_audio, has_video via ffprobe."""
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_streams",
            "-show_format",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        raise ASRError(f"ffprobe failed on {path}: {proc.stderr.strip()}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video" and s.get("codec_name") != "mjpeg"), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    dur_raw = (video or {}).get("duration") or (audio or {}).get("duration") or info.get("format", {}).get("duration")
    if dur_raw is None:
        raise ASRError(f"media has no duration: {path}")
    duration_ms = max(1, int(round(float(dur_raw) * 1000)))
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
        raise ASRError(f"ffmpeg audio extraction failed: {proc.stderr[-800:]}")
    return out


def download_source_media(url: str, dest_dir: Path) -> tuple[Path, str]:
    """Download a full video/audio recording from YouTube or public HTTPS URL via yt-dlp."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    meta_proc = subprocess.run(
        ["yt-dlp", "--no-playlist", "--dump-single-json", url],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    title = url
    if meta_proc.returncode == 0 and meta_proc.stdout.strip():
        try:
            meta = json.loads(meta_proc.stdout.splitlines()[-1])
            title = str(meta.get("title") or url)[:200]
        except ValueError:
            pass
    out_template = str(dest_dir / "source.%(ext)s")
    dl = subprocess.run(
        [
            "yt-dlp",
            "--no-playlist",
            "-f",
            "bv*[height<=1080]+ba/b[height<=1080]/b",
            "--merge-output-format",
            "mp4",
            "-o",
            out_template,
            url,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )
    if dl.returncode != 0:
        raise ASRError(f"yt-dlp download failed: {dl.stderr[-800:]}")
    candidates = sorted(dest_dir.glob("source.*"), key=lambda p: p.stat().st_size, reverse=True)
    if not candidates:
        raise ASRError("yt-dlp finished without writing a media file")
    return candidates[0], title


# ---------- Acoustic pitch + energy diarizer (zero external deps, runs on 16kHz PCM WAV) ----------


def _estimate_span_pitch_and_energy(samples: array.array, start_ms: int, end_ms: int) -> tuple[float, float] | None:
    """Zero-crossing / autocorrelation pitch estimate (Hz) + log RMS energy for a speech span."""
    a = max(0, min(len(samples), (start_ms * SAMPLE_RATE) // 1000))
    b = max(a, min(len(samples), (end_ms * SAMPLE_RATE) // 1000))
    if b - a < 640:  # <40 ms
        return None
    window = samples[a:b]
    # Subsample up to 0.5s around the middle of the span for fast pitch lag check
    if len(window) > 8000:
        mid = len(window) // 2
        window = window[mid - 4000 : mid + 4000]
    sq_sum = sum(float(x) * float(x) for x in window)
    rms = math.sqrt(sq_sum / len(window))
    if rms < 120.0:
        return None
    # Coarse autocorrelation over human fundamental frequency 75..360 Hz (lag 44..213 at 16 kHz)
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
    f0 = (8000.0 / best_lag) if (best_lag > 0 and best_corr >= 0.35) else 160.0
    return math.log2(max(f0, 50.0)), math.log10(max(rms, 1.0))


def diarize_wav_16k(wav_path: Path, words: Sequence[WordToken], max_speakers: int = 4) -> list[int]:
    """Assign speaker IDs (0, 1, ...) to words by grouping continuous speech turns and clustering voice pitch."""
    if not words:
        return []
    try:
        with wave.open(str(wav_path), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
            samples = array.array("h")
            samples.frombytes(raw)
    except Exception:
        return [0] * len(words)

    spans: list[list[int]] = []
    for idx, w in enumerate(words):
        if spans and (w.start_ms - words[spans[-1][-1]].end_ms) <= 550:
            spans[-1].append(idx)
        else:
            spans.append([idx])

    feats = [_estimate_span_pitch_and_energy(samples, words[s[0]].start_ms, words[s[-1]].end_ms) for s in spans]
    usable = [i for i, f in enumerate(feats) if f is not None]
    if len(usable) < 2:
        return [0] * len(words)

    # Agglomerative merge on log2(pitch) difference (0.38 octaves ~= distinct speaker register)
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


def parse_deepgram_response(payload: dict, fallback_language: str = "en") -> TranscriptResult:
    """Parse Deepgram /v1/listen JSON into verbatim WordTokens + speaker count."""
    channels = payload.get("results", {}).get("channels", [])
    if not channels:
        raise ASRError("Deepgram response contained no audio channels")
    alt = (channels[0].get("alternatives") or [{}])[0]
    detected_lang = str(channels[0].get("detected_language") or fallback_language or "en")
    raw_words = alt.get("words") or []
    tokens: list[WordToken] = []
    speakers_seen: set[int] = set()
    for item in raw_words:
        text = str(item.get("punctuated_word") or item.get("word") or "").strip()
        if not text:
            continue
        start_ms = max(0, int(round(float(item.get("start", 0.0)) * 1000)))
        end_ms = max(start_ms + 1, int(round(float(item.get("end", start_ms / 1000.0 + 0.05)) * 1000)))
        speaker = int(item.get("speaker", 0) or 0)
        speakers_seen.add(speaker)
        tokens.append(WordToken(text=text, start_ms=start_ms, end_ms=end_ms, speaker=speaker))

    # Normalize speaker IDs to 0..K-1 in order of appearance
    remap: dict[int, int] = {}
    normalized = tuple(
        WordToken(
            text=t.text,
            start_ms=t.start_ms,
            end_ms=t.end_ms,
            speaker=remap.setdefault(t.speaker, len(remap)),
        )
        for t in tokens
    )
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
    """Call Deepgram /v1/listen with Nova-3, smart_format, punctuate, and speaker diarization."""
    key = (api_key or os.environ.get("DEEPGRAM_API_KEY") or os.environ.get("VS_DEEPGRAM_API_KEY") or "").strip()
    if not key:
        raise ASRError("DEEPGRAM_API_KEY is not set")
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
    body = audio_path.read_bytes()
    if not body:
        raise ASRError("audio file is empty")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Token {key}",
            "Content-Type": "audio/wav",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise ASRError(f"Deepgram HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise ASRError(f"Deepgram connection error: {exc.reason}") from exc
    return parse_deepgram_response(payload, fallback_language=language or "en")


# ---------- Local faster-whisper provider ----------


def transcribe_faster_whisper(
    wav_path: Path,
    language: str | None = None,
    model_size: str | None = None,
) -> TranscriptResult:
    """Transcribe locally with faster-whisper word_timestamps=True + acoustic speaker diarization."""
    try:
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ASRError(
            "faster-whisper is not installed in this Python environment; install `faster-whisper` or set DEEPGRAM_API_KEY"
        ) from exc

    chosen = model_size or os.environ.get("CLIPBOT_WHISPER_MODEL", "base")
    model = WhisperModel(chosen, device="cpu", compute_type="int8")
    segments, info = model.transcribe(str(wav_path), language=language, word_timestamps=True, vad_filter=True)
    raw_tokens: list[WordToken] = []
    for seg in segments:
        for w in getattr(seg, "words", None) or []:
            txt = (w.word or "").strip()
            if not txt:
                continue
            s_ms = max(0, int(round(float(w.start) * 1000)))
            e_ms = max(s_ms + 1, int(round(float(w.end) * 1000)))
            raw_tokens.append(WordToken(text=txt, start_ms=s_ms, end_ms=e_ms, speaker=0))
    labels = diarize_wav_16k(wav_path, raw_tokens)
    tokens = tuple(
        WordToken(text=t.text, start_ms=t.start_ms, end_ms=t.end_ms, speaker=labels[i])
        for i, t in enumerate(raw_tokens)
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
        if not body:
            continue
        speaker = 0
        sp_match = speaker_tag_re.match(body)
        if sp_match:
            explicit_speakers = True
            speaker = int(sp_match.group(1))
            body = sp_match.group(2).strip()
        words = [w for w in body.split() if w]
        if not words:
            continue
        span_ms = max(len(words), end_ms - start_ms)
        total_chars = max(1, sum(len(w) for w in words))
        used = 0
        for w in words:
            w_start = start_ms + (span_ms * used) // total_chars
            used += len(w)
            w_end = max(w_start + 1, start_ms + (span_ms * used) // total_chars)
            raw_tokens.append(WordToken(text=w, start_ms=w_start, end_ms=min(end_ms, w_end), speaker=speaker))

    if not explicit_speakers and wav_path and wav_path.is_file():
        labels = diarize_wav_16k(wav_path, raw_tokens)
        raw_tokens = [
            WordToken(text=t.text, start_ms=t.start_ms, end_ms=t.end_ms, speaker=labels[i])
            for i, t in enumerate(raw_tokens)
        ]

    remap: dict[int, int] = {}
    tokens = tuple(
        WordToken(t.text, t.start_ms, t.end_ms, remap.setdefault(t.speaker, len(remap))) for t in raw_tokens
    )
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
) -> TranscriptResult:
    """Run the selected ASR provider (or auto: Deepgram Nova-3 -> faster-whisper -> sidecar SRT)."""
    wav = extract_wav_16k(media_path, work_dir / "audio_16k.wav")
    if srt_path:
        return transcribe_from_srt(Path(srt_path).read_text(encoding="utf-8"), wav_path=wav, language=language or "en")
    if provider == "srt":
        sidecar = Path(media_path).with_suffix(".srt")
        if not sidecar.is_file():
            raise ASRError(f"SRT provider requested, but no sidecar found at {sidecar}")
        return transcribe_from_srt(sidecar.read_text(encoding="utf-8"), wav_path=wav, language=language or "en")
    if provider == "deepgram":
        return transcribe_deepgram(wav, api_key=deepgram_api_key, language=language)
    if provider == "faster-whisper":
        return transcribe_faster_whisper(wav, language=language)

    # auto mode: prefer Deepgram Nova-3 when key is present, otherwise local faster-whisper
    has_dg = bool((deepgram_api_key or os.environ.get("DEEPGRAM_API_KEY") or os.environ.get("VS_DEEPGRAM_API_KEY") or "").strip())
    if has_dg:
        try:
            return transcribe_deepgram(wav, api_key=deepgram_api_key, language=language)
        except ASRError:
            pass
    return transcribe_faster_whisper(wav, language=language)
