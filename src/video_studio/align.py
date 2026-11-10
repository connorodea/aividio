"""Word-level caption timing via faster-whisper (imported lazily)."""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from video_studio.captions import Cue, cues_for_sentence

DEFAULT_MODEL_SIZE = "small"
DEFAULT_DEVICE = "cpu"
DEFAULT_COMPUTE_TYPE = "int8"


@dataclass(frozen=True)
class Word:
    text: str
    start_ms: int
    end_ms: int


def _load_wav_16k(path: Path):
    """Read a 16-bit PCM WAV and resample to 16 kHz mono float32, as Whisper expects.

    Decoding ourselves avoids faster-whisper's PyAV path, whose API changes between PyAV releases.
    """
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"{path.name}: expected 16-bit PCM")
        rate, channels = w.getframerate(), w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    if rate != 16000 and pcm.size:
        n = int(round(pcm.size * 16000 / rate))
        pcm = np.interp(np.linspace(0, pcm.size - 1, n), np.arange(pcm.size), pcm).astype(np.float32)
    return pcm


def _default_model_factory(model_size: str, device: str, compute_type: str):
    import faster_whisper

    return faster_whisper.WhisperModel(model_size, device=device, compute_type=compute_type)


class WhisperAligner:
    """Transcribes narration audio into word-level timings.

    faster-whisper is imported lazily so importing this module never pulls it in.
    """

    def __init__(
        self,
        model_size: str = DEFAULT_MODEL_SIZE,
        device: str = DEFAULT_DEVICE,
        compute_type: str = DEFAULT_COMPUTE_TYPE,
        model_factory: Callable[[str, str, str], object] | None = None,
    ) -> None:
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self._model_factory = model_factory or _default_model_factory
        self._model: object | None = None
        self._load_lock = threading.Lock()
        self.language: str | None = None  # language of the last transcription (detected when not given)

    def load(self) -> None:
        """Load the model, downloading it on first use. Later calls, and calls that arrive during a load, reuse it."""
        with self._load_lock:
            if self._model is None:
                self._model = self._model_factory(self.model_size, self.device, self.compute_type)

    def words(
        self,
        wav_path: str | Path,
        language: str | None = "en",
        initial_prompt: str | None = None,
        deadline: float | None = None,
    ) -> list[Word]:
        """Word timings for `wav_path`. `language=None` lets Whisper detect it; see `self.language` afterwards.

        `deadline` (a time.monotonic() value) stops transcription between segments with TimeoutError."""
        self.load()
        path = Path(wav_path)
        audio: object = str(path)
        if path.suffix.lower() == ".wav" and path.is_file():
            import wave

            try:
                audio = _load_wav_16k(path)
            except (wave.Error, EOFError):
                pass  # not a PCM WAV we can read; let faster-whisper decode it
        options = {"initial_prompt": initial_prompt} if initial_prompt else {}
        segments, info = self._model.transcribe(
            audio,
            language=language,
            word_timestamps=True,
            vad_filter=False,
            beam_size=1,
            temperature=0.0,
            **options,
        )
        self.language = getattr(info, "language", None) or language
        raw: list[Word] = []
        for segment in segments:
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError("transcription deadline passed")
            for w in segment.words or []:
                text = w.word.strip()
                if not text:
                    continue
                start_ms = max(0, round(float(w.start) * 1000))
                end_ms = max(start_ms + 1, round(float(w.end) * 1000))
                raw.append(Word(text, start_ms, end_ms))
        raw.sort(key=lambda word: (word.start_ms, word.end_ms))
        clamped: list[Word] = []
        for word in raw:
            start = word.start_ms
            if clamped and start < clamped[-1].end_ms:
                start = clamped[-1].end_ms
            end = max(start + 1, word.end_ms)
            clamped.append(Word(word.text, start, end))
        return clamped


def _chunk(items: list, max_words: int) -> list[list]:
    if max_words < 1:
        raise ValueError("max_words must be >= 1")
    return [items[i : i + max_words] for i in range(0, len(items), max_words)]


def _script_text(script_words: list[str], chunk_sizes: list[int]) -> list[str]:
    """Distribute script words over chunks proportionally to recognised counts."""
    n = len(script_words)
    if n == 0:
        return [""] * len(chunk_sizes)
    total_rec = sum(chunk_sizes)
    texts: list[str] = []
    taken = 0
    cumulative = 0
    for i, size in enumerate(chunk_sizes):
        cumulative += size
        if i == len(chunk_sizes) - 1:
            boundary = n
        elif total_rec:
            boundary = round(n * cumulative / total_rec)
        else:
            boundary = min(n, taken + max(1, -(-n // len(chunk_sizes))))
        boundary = max(taken, min(boundary, n))
        texts.append(" ".join(script_words[taken:boundary]))
        taken = boundary
    if taken < n:  # rounding may strand tail words; fold them into the last cue
        tail = " ".join(script_words[taken:n])
        texts[-1] = f"{texts[-1]} {tail}" if texts[-1] else tail
    return texts


def align_cues(
    sentences: list[str],
    spans: list[tuple[int, int]],
    words: list[Word],
    max_words: int,
) -> list[Cue]:
    """Build cues timed from recognised words but worded from the script."""
    if len(sentences) != len(spans):
        raise ValueError("sentences and spans must have equal length")
    cues: list[Cue] = []
    prev_end = 0
    for sentence, (span_start, span_end) in zip(sentences, spans, strict=True):
        span_end = max(span_start + 1, span_end)
        recognised = [w for w in words if span_start <= (w.start_ms + w.end_ms) / 2 < span_end]
        if not recognised:
            start = max(span_start, prev_end)
            duration = max(1, span_end - start)
            cues.extend(cues_for_sentence(sentence, start, duration, max_words))
            prev_end = start + duration
            continue
        chunks = _chunk(recognised, max_words)
        texts = _script_text(sentence.split(), [len(c) for c in chunks])
        for i, chunk in enumerate(chunks):
            start = max(chunk[0].start_ms, span_start, prev_end)
            if i == len(chunks) - 1:
                end = min(span_end, chunk[-1].end_ms)
            else:
                end = min(span_end, chunks[i + 1][0].start_ms)
            end = max(start + 1, end)
            script_words = texts[i].split()
            timed = None
            if script_words and len(script_words) == len(chunk):
                # One recognised word per script word: keep Whisper's timing, the script's spelling.
                timed = tuple(
                    (t, min(max(w.start_ms, start), end - 1), min(max(w.end_ms, w.start_ms + 1, start + 1), end))
                    for t, w in zip(script_words, chunk, strict=True)
                )
            cues.append(Cue(texts[i], start, end - start, timed))
            prev_end = end
    return cues
