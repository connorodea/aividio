"""Speaker labels for a transcript, from the audio alone (numpy only, no model download).

Words are grouped into spans of continuous speech. Each span gets a voice fingerprint: its mean
log-mel spectrum, with the file's own average removed so the room and microphone cancel out, plus its
median pitch. Spans are then merged, nearest first, until no two groups are closer than a threshold.

This separates voices that differ in pitch or tone, such as an interviewer and a guest. It is not a
neural diarizer: two similar voices can merge, and overlapping speech goes to one speaker.
"""

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

SAMPLE_RATE = 16000
FRAME = 400  # 25 ms
HOP = 160  # 10 ms
N_FFT = 512
N_MELS = 24
MIN_SPAN_MS = 300  # shorter spans are folded into the previous or next one
SPAN_GAP_MS = 500  # a longer pause starts a new span
MIN_F0, MAX_F0 = 70.0, 400.0
VOICED_CORR = 0.45  # autocorrelation peak that counts a frame as voiced
SPECTRUM_WEIGHT = 1.0
PITCH_WEIGHT = 6.0  # one octave of pitch difference counts as this many units of spectral distance
MERGE_DISTANCE = 2.2


@dataclass(frozen=True)
class SpeakerWord:
    start_ms: int
    end_ms: int


def _mel_filters() -> np.ndarray:
    def hz_to_mel(f):
        return 2595.0 * np.log10(1.0 + f / 700.0)

    def mel_to_hz(m):
        return 700.0 * (10.0 ** (m / 2595.0) - 1.0)

    points = mel_to_hz(np.linspace(hz_to_mel(80.0), hz_to_mel(SAMPLE_RATE / 2 - 200), N_MELS + 2))
    bins = np.floor((N_FFT + 1) * points / SAMPLE_RATE).astype(int)
    bank = np.zeros((N_MELS, N_FFT // 2 + 1))
    for i in range(N_MELS):
        lo, mid, hi = bins[i], bins[i + 1], bins[i + 2]
        mid, hi = max(mid, lo + 1), max(hi, mid + 1)
        bank[i, lo:mid] = np.linspace(0.0, 1.0, mid - lo, endpoint=False)
        bank[i, mid:hi] = np.linspace(1.0, 0.0, hi - mid, endpoint=False)
    return bank


def _frames(pcm: np.ndarray) -> np.ndarray:
    if pcm.size < FRAME:
        pcm = np.pad(pcm, (0, FRAME - pcm.size))
    count = 1 + (pcm.size - FRAME) // HOP
    index = np.arange(FRAME)[None, :] + HOP * np.arange(count)[:, None]
    return pcm[index]


def _pitch(frames: np.ndarray) -> np.ndarray:
    """Per-frame fundamental frequency in Hz, NaN where the frame is not clearly voiced."""
    lo, hi = int(SAMPLE_RATE / MAX_F0), int(SAMPLE_RATE / MIN_F0)
    centred = frames - frames.mean(axis=1, keepdims=True)
    spectrum = np.fft.rfft(centred, n=2 * FRAME, axis=1)
    corr = np.fft.irfft(spectrum * np.conj(spectrum), axis=1)[:, : hi + 1]
    zero = corr[:, :1]
    with np.errstate(divide="ignore", invalid="ignore"):
        norm = corr / np.where(zero > 1e-9, zero, np.nan)
    window = norm[:, lo : hi + 1]
    lag = window.argmax(axis=1) + lo
    peak = window.max(axis=1)
    out = np.where(peak >= VOICED_CORR, SAMPLE_RATE / lag, np.nan)
    return out


def _features(pcm: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-frame log-mel (frames x mels), pitch, and a mask of frames loud enough to be speech."""
    frames = _frames(pcm.astype(np.float64))
    energy = np.sqrt((frames**2).mean(axis=1))
    window = np.hanning(FRAME)
    power = np.abs(np.fft.rfft(frames * window, n=N_FFT, axis=1)) ** 2
    mel = np.log(power @ _mel_filters().T + 1e-10)
    loud = energy > max(energy.max() * 0.1, 1e-4)
    return mel, _pitch(frames), loud


def group_spans(words: Sequence[SpeakerWord]) -> list[list[int]]:
    """Word indices grouped into runs of continuous speech; short runs join a neighbour."""
    spans: list[list[int]] = []
    for i, w in enumerate(words):
        if spans and w.start_ms - words[spans[-1][-1]].end_ms <= SPAN_GAP_MS:
            spans[-1].append(i)
        else:
            spans.append([i])
    merged: list[list[int]] = []
    for span in spans:
        length = words[span[-1]].end_ms - words[span[0]].start_ms
        if merged and length < MIN_SPAN_MS:
            merged[-1].extend(span)
        else:
            merged.append(span)
    if len(merged) > 1 and words[merged[0][-1]].end_ms - words[merged[0][0]].start_ms < MIN_SPAN_MS:
        merged[1] = merged[0] + merged[1]
        merged.pop(0)
    return merged


def _span_print(mel, pitch, loud, start_ms: int, end_ms: int) -> tuple[np.ndarray, float] | None:
    a, b = max(0, start_ms // 10), max(0, end_ms // 10)
    keep = loud[a:b]
    if not keep.any():
        return None
    spectrum = mel[a:b][keep].mean(axis=0)
    voiced = pitch[a:b][keep]
    voiced = voiced[~np.isnan(voiced)]
    return spectrum, (float(np.log2(np.median(voiced))) if voiced.size else float("nan"))


def _distance(a, b) -> float:
    spectral = float(np.sqrt(np.mean((a[0] - b[0]) ** 2)))
    if np.isnan(a[1]) or np.isnan(b[1]):
        return SPECTRUM_WEIGHT * spectral
    return SPECTRUM_WEIGHT * spectral + PITCH_WEIGHT * abs(a[1] - b[1])


def label_speakers(
    pcm: np.ndarray,
    words: Sequence[SpeakerWord],
    max_speakers: int = 8,
    merge_distance: float = MERGE_DISTANCE,
) -> list[int]:
    """A speaker number per word (0 for whoever speaks first), from 16 kHz mono float audio.

    Returns all zeros when there is one speaker or too little speech to tell."""
    if not words:
        return []
    spans = group_spans(words)
    mel, pitch, loud = _features(pcm)
    prints = [_span_print(mel, pitch, loud, words[s[0]].start_ms, words[s[-1]].end_ms) for s in spans]
    usable = [i for i, p in enumerate(prints) if p is not None]
    if len(usable) < 2:
        return [0] * len(words)
    mean_spectrum = np.mean([prints[i][0] for i in usable], axis=0)
    prints = [None if p is None else (p[0] - mean_spectrum, p[1]) for p in prints]

    clusters: list[list[int]] = [[i] for i in usable]
    centres = [prints[i] for i in usable]
    weights = [words[spans[i][-1]].end_ms - words[spans[i][0]].start_ms for i in usable]
    while len(clusters) > 1:
        best, pair = None, None
        for x in range(len(clusters)):
            for y in range(x + 1, len(clusters)):
                d = _distance(centres[x], centres[y])
                if best is None or d < best:
                    best, pair = d, (x, y)
        if best > merge_distance and len(clusters) <= max_speakers:
            break
        x, y = pair
        wx, wy = weights[x], weights[y]
        spec = (centres[x][0] * wx + centres[y][0] * wy) / (wx + wy)
        px, py = centres[x][1], centres[y][1]
        if np.isnan(px):
            f0 = py
        elif np.isnan(py):
            f0 = px
        else:
            f0 = (px * wx + py * wy) / (wx + wy)
        clusters[x] += clusters[y]
        centres[x] = (spec, f0)
        weights[x] = wx + wy
        for lst in (clusters, centres, weights):
            lst.pop(y)

    owner = {}
    for number, members in enumerate(clusters):
        for i in members:
            owner[i] = number
    labels = []
    for i, span in enumerate(spans):
        labels.extend([owner.get(i, -1)] * len(span))
    return _renumber(labels)


def _renumber(labels: list[int]) -> list[int]:
    """Number speakers by first appearance; spans with no usable audio take the previous speaker's label."""
    order: dict[int, int] = {}
    out: list[int] = []
    last = 0
    for label in labels:
        if label < 0:
            out.append(last)
            continue
        last = order.setdefault(label, len(order))
        out.append(last)
    return out


def label_wav(wav_path, words: Sequence[SpeakerWord], max_speakers: int = 8) -> list[int]:
    """`label_speakers` for a 16-bit PCM WAV file of any sample rate."""
    from pathlib import Path

    from video_studio.align import _load_wav_16k

    return label_speakers(_load_wav_16k(Path(wav_path)), words, max_speakers)
