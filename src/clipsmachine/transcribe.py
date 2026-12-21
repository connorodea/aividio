"""Transcribe audio to timed segments + words using faster-whisper."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Word:
    start: float
    end: float
    text: str


@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: list[Word] = field(default_factory=list)


@dataclass
class Transcript:
    segments: list[Segment]
    language: str
    duration: float

    @property
    def text(self) -> str:
        return " ".join(s.text.strip() for s in self.segments).strip()


def _load_wav_mono16k(wav_path: str):
    """Read a 16 kHz mono PCM wav into a float32 numpy array in [-1, 1].

    We decode with the stdlib ``wave`` module and feed the array straight to
    Whisper. This avoids faster-whisper's PyAV decode path, whose call
    signature breaks across PyAV versions.
    """
    import wave

    import numpy as np

    with wave.open(wav_path, "rb") as wf:
        frames = wf.readframes(wf.getnframes())
        sampwidth = wf.getsampwidth()
    if sampwidth != 2:
        raise ValueError(f"expected 16-bit PCM wav, got {sampwidth * 8}-bit")
    audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return audio


def transcribe(
    wav_path: str,
    model_name: str = "base",
    device: str = "cpu",
    compute_type: str = "int8",
) -> Transcript:
    """Run Whisper. First call downloads the model weights (one-time)."""
    from faster_whisper import WhisperModel

    model = WhisperModel(model_name, device=device, compute_type=compute_type)
    audio = _load_wav_mono16k(wav_path)
    seg_iter, info = model.transcribe(audio, word_timestamps=True)

    segments: list[Segment] = []
    for s in seg_iter:
        words = [Word(w.start, w.end, w.word) for w in (s.words or []) if w.start is not None and w.end is not None]
        segments.append(Segment(s.start, s.end, s.text, words))

    return Transcript(
        segments=segments,
        language=info.language,
        duration=float(getattr(info, "duration", 0.0)),
    )
