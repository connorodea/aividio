"""Speaker labels for a transcript, from the audio alone (numpy only, no model download).

Words are grouped into spans of continuous speech. Each span gets a voice fingerprint: its mean
log-mel spectrum, with the file's own average removed so the room and microphone cancel out, plus its
median pitch. Spans are then merged, nearest first, until no two groups are closer than a threshold.

This separates voices that differ in pitch or tone, such as an interviewer and a guest. It is not a
neural diarizer: two similar voices can merge, and overlapping speech goes to one speaker.
"""

import wave
from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
from math import isqrt
from sys import maxsize

import numpy as np

SAMPLE_RATE = 16000
FRAME = 400  # 25 ms
HOP = 160  # 10 ms
N_FFT = 512
N_MELS = 24
BLOCK_FRAMES = 256  # bound temporary FFT, power and autocorrelation arrays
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
    return np.lib.stride_tricks.sliding_window_view(pcm, FRAME)[::HOP]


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


def _blocks(frames, start=0, stop=maxsize):
    stop = min(stop, len(frames))
    for first in range(start, stop, BLOCK_FRAMES):
        yield frames[first : min(first + BLOCK_FRAMES, stop)].astype(np.float64, copy=False)


def _wav_blocks(reader, start=0, stop=maxsize):
    """Decode just the samples covered by a block, preserving _load_wav_16k's interpolation grid."""
    rate, channels, samples = reader.getframerate(), reader.getnchannels(), reader.getnframes()
    output = int(round(samples * SAMPLE_RATE / rate))
    stop = min(stop, max(1, 1 + (output - FRAME) // HOP))
    for first in range(start, stop, BLOCK_FRAMES):
        begin = first * HOP
        end = min(output, (min(first + BLOCK_FRAMES, stop) - 1) * HOP + FRAME)
        left, right = begin, end
        positions = None
        if rate != SAMPLE_RATE and end > begin:
            # np.linspace(0, samples - 1, output), sliced without allocating the recording.
            positions = np.arange(begin, end, dtype=np.float64) * ((samples - 1) / (output - 1) if output > 1 else 0)
            if end == output and output > 1:
                positions[-1] = samples - 1
            left, right = int(positions[0]), min(samples, int(positions[-1]) + 2)
        reader.setpos(left)
        pcm = np.frombuffer(reader.readframes(right - left), dtype="<i2").astype(np.float32) / 32768.0
        if pcm.size != (right - left) * channels:
            raise ValueError("truncated PCM audio")
        if channels > 1:
            pcm = pcm.reshape(-1, channels).mean(axis=1)
        if positions is not None:
            pcm = np.interp(positions, np.arange(left, right), pcm).astype(np.float32)
        yield _frames(pcm).astype(np.float64, copy=False)


def _energy(frames):
    return np.sqrt((frames**2).mean(axis=1))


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


def _span_print(blocks, threshold, window, bank):
    total = np.zeros(N_MELS)
    count = 0
    # Every finite pitch is SAMPLE_RATE / integer lag. A histogram retains the exact median
    # without storing one value per frame of a long uninterrupted speech span.
    pitch_counts = np.zeros(int(SAMPLE_RATE / MIN_F0) + 1, dtype=np.int64)
    for block in blocks:
        voiced_frames = block[_energy(block) > threshold]
        if not len(voiced_frames):
            continue
        power = np.abs(np.fft.rfft(voiced_frames * window, n=N_FFT, axis=1)) ** 2
        mel = np.log(power @ bank + 1e-10)
        mel[0] += total
        total = mel.sum(axis=0)
        count += len(mel)
        hz = _pitch(voiced_frames)
        lags = np.rint(SAMPLE_RATE / hz[~np.isnan(hz)]).astype(int)
        pitch_counts += np.bincount(lags, minlength=len(pitch_counts))
    if not count:
        return None
    seen = pitch_counts.cumsum()
    pitch = float("nan")
    if seen[-1]:
        # The two central values exchange order when converting lag to Hz.
        middle = np.searchsorted(seen, [(seen[-1] - 1) // 2, seen[-1] // 2], side="right")
        pitch = float(np.log2((SAMPLE_RATE / middle).mean()))
    return total / count, pitch


def _distances(spec_a, pitch_a, spec_b, pitch_b):
    spectral = SPECTRUM_WEIGHT * np.sqrt(np.mean((spec_a - spec_b) ** 2, axis=-1))
    delta = np.abs(pitch_a - pitch_b)
    return spectral + PITCH_WEIGHT * np.where(np.isnan(delta), 0.0, delta)


def _clusters(centres, weights, max_speakers, merge_distance):
    """Exact closest-centroid merges, with one winning pair per square tile.

    For n initial spans a tile has about sqrt(n) rows and columns. The winners and the
    largest scratch tile take O(n) space. Only tiles touching a retired or moved centre
    can change. Even rebuilding all of those tiles each merge costs O(n**2.5) total
    distance evaluations; normally most tiles keep their winner.
    """
    n = len(centres)
    spectra = np.stack([c[0] for c in centres])
    pitches = np.array([c[1] for c in centres])
    alive = np.ones(n, dtype=bool)
    parent = list(range(n))
    width = isqrt(n - 1) + 1
    groups = [np.arange(start, min(start + width, n)) for start in range(0, n, width)]
    absent = (float("inf"), n, n)

    def winner(left, right):
        rows = groups[left][alive[groups[left]]]
        cols = groups[right][alive[groups[right]]]
        if not len(rows) or not len(cols) or (left == right and len(rows) < 2):
            return absent
        scores = _distances(spectra[rows, None], pitches[rows, None], spectra[cols], pitches[cols])
        if left == right:
            scores[np.tril_indices(len(rows))] = np.inf
        i, j = np.unravel_index(scores.argmin(), scores.shape)
        return float(scores[i, j]), int(rows[i]), int(cols[j])

    pairs = {(a, b): winner(a, b) for a in range(len(groups)) for b in range(a, len(groups))}
    for remaining in range(n, 1, -1):
        # Original cluster order is the lowest surviving span index. Compare both IDs to
        # preserve the old nested loop's first pair on an exact distance tie.
        best, x, y = min(pairs.values())
        if best > merge_distance and remaining <= max_speakers:
            break
        wx, wy = weights[x], weights[y]
        spectra[x] = (spectra[x] * wx + spectra[y] * wy) / (wx + wy)
        px, py = pitches[x], pitches[y]
        if np.isnan(px):
            pitches[x] = py
        elif not np.isnan(py):
            pitches[x] = (px * wx + py * wy) / (wx + wy)
        weights[x] += wy
        parent[y] = x
        alive[y] = False

        moved, retired = x // width, y // width
        new_scores = _distances(spectra[x], pitches[x], spectra, pitches)
        new_scores[~alive] = new_scores[x] = np.inf
        for (left, right), old in pairs.items():
            if moved not in (left, right) and retired not in (left, right):
                continue
            if x in old[1:] or y in old[1:]:
                pairs[left, right] = winner(left, right)
            elif moved in (left, right):
                others = groups[right if moved == left else left]
                z = int(others[new_scores[others].argmin()])
                if np.isfinite(new_scores[z]):
                    new = (float(new_scores[z]), min(x, z), max(x, z))
                    pairs[left, right] = min(old, new)
    # Each merge retained the smaller ID, so its parent is already resolved in this pass.
    for i in range(n):
        parent[i] = parent[parent[i]]
    return parent


def _identify(blocks, words, max_speakers, merge_distance):
    if not words:
        return [], False
    spans = group_spans(words)
    # The loudness threshold is relative to the entire recording, including gaps outside words.
    peak = np.float64(0)
    for block in blocks():
        peak = np.maximum(peak, _energy(block).max())
    threshold = max(peak * 0.1, 1e-4)
    window, bank = np.hanning(FRAME), _mel_filters().T
    centres, weights, usable = [], [], []
    for i, span in enumerate(spans):
        start, end = words[span[0]].start_ms, words[span[-1]].end_ms
        features = _span_print(blocks(max(0, start // 10), max(0, end // 10)), threshold, window, bank)
        if features is not None:
            usable.append(i)
            centres.append(features)
            weights.append(end - start)
    if len(usable) < 2:
        return [0] * len(words), bool(centres and np.isfinite(centres[0][1]))
    mean_spectrum = np.mean([spectrum for spectrum, _ in centres], axis=0)
    centres = [(spectrum - mean_spectrum, pitch) for spectrum, pitch in centres]
    owner = dict(zip(usable, _clusters(centres, weights, max_speakers, merge_distance), strict=True))
    labels = []
    for i, span in enumerate(spans):
        labels.extend([owner.get(i, -1)] * len(span))
    pitched_spans = dict.fromkeys(owner.values(), 0)
    for index, centre in zip(usable, centres, strict=True):
        if np.isfinite(centre[1]):
            pitched_spans[owner[index]] += 1
    minimum = 1 if len(pitched_spans) == 1 else 2
    return _renumber(labels), all(count >= minimum for count in pitched_spans.values())


def label_speakers(
    pcm: np.ndarray,
    words: Sequence[SpeakerWord],
    max_speakers: int = 8,
    merge_distance: float = MERGE_DISTANCE,
) -> list[int]:
    """One speaker number per word in 16 kHz mono float audio. Unknown spans inherit the previous label."""
    if not words:
        return []
    labels, _ = _identify(partial(_blocks, _frames(pcm)), words, max_speakers, merge_distance)
    return labels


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


def _identify_wav(wav_path, words, max_speakers):
    with wave.open(str(wav_path), "rb") as reader:
        if reader.getsampwidth() != 2:
            raise ValueError("expected 16-bit PCM")
        return _identify(partial(_wav_blocks, reader), words, max_speakers, MERGE_DISTANCE)


def label_wav(wav_path, words: Sequence[SpeakerWord], max_speakers: int = 8) -> list[int]:
    """Speaker numbers for a 16-bit PCM WAV file of any sample rate. Reads bounded windows of source audio."""
    labels, _ = _identify_wav(wav_path, words, max_speakers)
    return labels


def supported_wav_labels(wav_path, words: Sequence[SpeakerWord], max_speakers: int = 8) -> list[int] | None:
    """Return labels if each proposed speaker has repeated pitched spans (one span suffices for one speaker).

    Silent or unpitched spans do not count as evidence. This support check cannot distinguish sustained music
    from a voice and is not a calibrated confidence score.
    """
    labels, supported = _identify_wav(wav_path, words, max_speakers)
    return labels if supported else None
