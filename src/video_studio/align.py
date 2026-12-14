"""Word-level caption timing via faster-whisper (imported lazily)."""

import math
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from video_studio.captions import Cue

DEFAULT_MODEL_SIZE = "small"
DEFAULT_DEVICE = "cpu"
DEFAULT_COMPUTE_TYPE = "int8"
CAPTION_GAP_MS = 900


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


def _first_audible_sample(audio, threshold: float) -> int | None:
    import numpy as np

    for start in range(0, audio.size, 16_000):
        audible = np.flatnonzero(np.abs(audio[start : start + 16_000]) > threshold)
        if audible.size:
            return start + int(audible[0])
    return None


def _audible_bounds_ms(audio) -> tuple[int, int] | None:
    """Limit word timestamps to the audible part of decoded 16 kHz PCM."""
    if not audio.size:
        return None
    peak = max(abs(float(audio.min())), abs(float(audio.max())))
    threshold = min(0.004, peak * 0.02)
    first = _first_audible_sample(audio, threshold)
    if first is None:
        return None
    trailing = _first_audible_sample(audio[::-1], threshold)
    return math.ceil(first / 16), math.floor((audio.size - trailing) / 16)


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
        path = Path(wav_path)
        audio: object = str(path)
        bounds = None
        if path.suffix.lower() == ".wav" and path.is_file():
            import wave

            try:
                audio = _load_wav_16k(path)
                bounds = _audible_bounds_ms(audio)
                if bounds is None:
                    self.language = language
                    return []
            except (wave.Error, EOFError):
                pass  # not a PCM WAV we can read; let faster-whisper decode it
        self.load()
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
            start, end = word.start_ms, word.end_ms
            if bounds is not None:
                start, end = max(start, bounds[0]), min(end, bounds[1])
                if end <= start:
                    continue
            if clamped and start < clamped[-1].end_ms:
                start = clamped[-1].end_ms
            if bounds is not None and start >= bounds[1]:
                break
            end = max(start + 1, end)
            clamped.append(Word(word.text, start, end))
        return clamped


def _word_key(text: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKC", text).casefold() if unicodedata.category(char)[0] in "LMN"
    )


def reference_words(text: str) -> list[str]:
    """Extract script words that can be matched to spoken words."""
    return [word for word in text.split() if _word_key(word)]


def match_reference(reference: Sequence[str], recognised: Sequence[str]) -> dict[int, str]:
    """Map recognised word indices to reference spellings through ordered lexical matches."""
    expected_keys = [_word_key(word) for word in reference]
    spoken_keys = [_word_key(word) for word in recognised]
    if expected_keys == spoken_keys:
        return dict(enumerate(reference))
    # Let the matcher exclude very common tokens as initial anchors on long inputs.
    # It still includes them when they extend an adjacent match.
    matcher = SequenceMatcher(None, expected_keys, spoken_keys)
    return {
        block.b + offset: reference[block.a + offset]
        for block in matcher.get_matching_blocks()
        for offset in range(block.size)
    }


def _distribute_span(tokens: Sequence[str], start_ms: int, end_ms: int) -> list[tuple[str, int, int]]:
    """Distribute `[start_ms, end_ms]` across `tokens` proportionally by alphanumeric character weight."""
    if not tokens:
        return []
    span = max(len(tokens), end_ms - start_ms)
    weights = [max(1, len(_word_key(tok))) for tok in tokens]
    total = sum(weights)
    out: list[tuple[str, int, int]] = []
    acc = 0
    cursor = start_ms
    for idx, (tok, weight) in enumerate(zip(tokens, weights, strict=True)):
        acc += weight
        if idx == len(tokens) - 1:
            nxt = max(cursor + 1, start_ms + span)
        else:
            remaining = len(tokens) - idx - 1
            raw_end = start_ms + round(span * acc / total)
            nxt = max(cursor + 1, min(start_ms + span - remaining, raw_end))
        out.append((tok, cursor, nxt))
        cursor = nxt
    return out


def forced_align_words(
    reference: Sequence[str],
    recognised: Sequence[Word],
    span_start: int,
    span_end: int,
) -> list[tuple[str, int, int]]:
    """Forced-align ASR word timestamps onto ground-truth script tokens.

    Preserves 100% of ground-truth spelling, numbers, and punctuation (`"open truss"`, `"In 1940"`,
    `"42 mph"`) while anchoring timings to Whisper's recognized word boundaries.
    """
    ref = list(reference)
    if not ref:
        return []
    if not recognised:
        return _distribute_span(ref, span_start, max(span_start + len(ref), span_end))

    ref_keys = [_word_key(w) for w in ref]
    asr_keys = [_word_key(w.text) for w in recognised]
    matcher = SequenceMatcher(None, ref_keys, asr_keys, autojunk=False)
    opcodes = matcher.get_opcodes()

    # Map each reference token index to (start_ms, end_ms) or None when deleted by ASR.
    slots: list[tuple[int, int] | None] = [None] * len(ref)
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            for offset in range(i2 - i1):
                w = recognised[j1 + offset]
                slots[i1 + offset] = (w.start_ms, w.end_ms)
        elif tag == "replace":
            seg_start = recognised[j1].start_ms
            seg_end = recognised[j2 - 1].end_ms
            distributed = _distribute_span(ref[i1:i2], seg_start, max(seg_start + (i2 - i1), seg_end))
            for offset, (_, s_ms, e_ms) in enumerate(distributed):
                slots[i1 + offset] = (s_ms, e_ms)

    # Interpolate any ASR-dropped reference tokens cleanly between neighboring anchors.
    idx = 0
    while idx < len(ref):
        if slots[idx] is not None:
            idx += 1
            continue
        run_start = idx
        while idx < len(ref) and slots[idx] is None:
            idx += 1
        run_end = idx
        run_tokens = ref[run_start:run_end]
        left_ms = slots[run_start - 1][1] if run_start > 0 and slots[run_start - 1] is not None else span_start
        right_ms = slots[run_end][0] if run_end < len(ref) and slots[run_end] is not None else span_end

        if right_ms - left_ms < len(run_tokens) * 30:
            # Tight gap (e.g. dropped leading word "In" right at span_start): carve proportional time from neighbor.
            if run_end < len(ref) and slots[run_end] is not None:
                nxt_start, nxt_end = slots[run_end]
                avail = max(len(run_tokens) + 1, nxt_end - left_ms)
                combined = _distribute_span([*run_tokens, ref[run_end]], left_ms, left_ms + avail)
                for off, (_, s_ms, e_ms) in enumerate(combined[:-1]):
                    slots[run_start + off] = (s_ms, e_ms)
                slots[run_end] = (combined[-1][1], combined[-1][2])
                continue
            if run_start > 0 and slots[run_start - 1] is not None:
                prev_start, _prev_end = slots[run_start - 1]
                avail = max(len(run_tokens) + 1, max(right_ms, span_end) - prev_start)
                combined = _distribute_span([ref[run_start - 1], *run_tokens], prev_start, prev_start + avail)
                slots[run_start - 1] = (combined[0][1], combined[0][2])
                for off, (_, s_ms, e_ms) in enumerate(combined[1:]):
                    slots[run_start + off] = (s_ms, e_ms)
                continue

        distributed = _distribute_span(run_tokens, left_ms, max(left_ms + len(run_tokens), right_ms))
        for off, (_, s_ms, e_ms) in enumerate(distributed):
            slots[run_start + off] = (s_ms, e_ms)

    # Clamp monotonically into [span_start, span_end].
    clamped: list[tuple[str, int, int]] = []
    cursor = span_start
    total_tokens = len(ref)
    for pos, (tok, slot) in enumerate(zip(ref, slots, strict=True)):
        assert slot is not None
        remaining = total_tokens - pos - 1
        max_start = max(cursor, span_end - remaining - 1)
        s_ms = min(max(slot[0], cursor, span_start), max_start)
        e_ms = min(max(slot[1], s_ms + 1), max(s_ms + 1, span_end - remaining))
        clamped.append((tok, s_ms, e_ms))
        cursor = e_ms
    return clamped


def forced_align_cues(
    sentences: list[str],
    spans: list[tuple[int, int]],
    words: list[Word],
    max_words: int,
) -> list[Cue]:
    """Build word-timed cues using ground-truth script spelling aligned to ASR word timestamps."""
    if len(sentences) != len(spans):
        raise ValueError("sentences and spans must have equal length")
    if max_words < 1:
        raise ValueError("max_words must be >= 1")

    cues: list[Cue] = []
    prev_end = 0
    for sentence, (span_start, span_end) in zip(sentences, spans, strict=True):
        ref = reference_words(sentence)
        if not ref:
            continue
        recognised = [word for word in words if 2 * span_start <= word.start_ms + word.end_ms < 2 * span_end]
        aligned = forced_align_words(ref, recognised, max(span_start, prev_end), span_end)
        timed: list[tuple[str, int, int]] = []
        for text, start, end in aligned:
            start = max(start, span_start, prev_end)
            end = min(max(end, start + 1), max(start + 1, span_end))
            if timed and (len(timed) == max_words or start - prev_end >= CAPTION_GAP_MS):
                cues.append(_timed_cue(timed))
                timed.clear()
            timed.append((text, start, end))
            prev_end = end
        if timed:
            cues.append(_timed_cue(timed))
    return cues


def align_cues(
    sentences: list[str],
    spans: list[tuple[int, int]],
    words: list[Word],
    max_words: int,
    *,
    force_reference: bool = False,
) -> list[Cue]:
    """Use speech timestamps and text, with reference spelling for verified matches (or forced alignment)."""
    if force_reference:
        return forced_align_cues(sentences, spans, words, max_words)
    if len(sentences) != len(spans):
        raise ValueError("sentences and spans must have equal length")
    if max_words < 1:
        raise ValueError("max_words must be >= 1")

    cues: list[Cue] = []
    prev_end = 0
    for sentence, (span_start, span_end) in zip(sentences, spans, strict=True):
        recognised = [word for word in words if 2 * span_start <= word.start_ms + word.end_ms < 2 * span_end]
        reference = match_reference(reference_words(sentence), [word.text for word in recognised])
        timed: list[tuple[str, int, int]] = []
        for index, word in enumerate(recognised):
            start = max(word.start_ms, span_start, prev_end)
            end = min(word.end_ms, span_end)
            if end <= start:
                continue
            if timed and (len(timed) == max_words or start - prev_end >= CAPTION_GAP_MS):
                cues.append(_timed_cue(timed))
                timed.clear()
            timed.append((reference.get(index, word.text), start, end))
            prev_end = end
        if timed:
            cues.append(_timed_cue(timed))
    return cues


def _timed_cue(words: Sequence[tuple[str, int, int]]) -> Cue:
    start = words[0][1]
    return Cue(" ".join(word[0] for word in words), start, words[-1][2] - start, tuple(words))


def align_sentences(
    words: Sequence[Word],
    language: str = "en",
    *,
    pause_gap_ms: int = CAPTION_GAP_MS,
    use_spacy: bool = True,
) -> list[Cue]:
    """Segment word-level Whisper alignments into sentence-level Cues (spaCy or multilingual rules)."""
    from video_studio.subtitle_quality import segment_words_to_cues

    return segment_words_to_cues(words, language=language, pause_gap_ms=pause_gap_ms, use_spacy=use_spacy)
