"""WAV helpers (stdlib only). All narration is normalised to one PCM format."""

import wave
from pathlib import Path

SAMPLE_RATE = 22050
GAP_MS = 250


def wav_duration_ms(path: Path) -> int:
    with wave.open(str(path), "rb") as w:
        return round(w.getnframes() * 1000 / w.getframerate())


def concat_wavs(
    parts: list[Path],
    out_path: Path,
    gap_ms: int = GAP_MS,
    pauses_ms: list[int] | None = None,
    lead_ms: int = 0,
) -> list[tuple[int, int]]:
    """Join WAVs with silence between them. Returns (start_ms, duration_ms) per part.

    `pauses_ms[i]` is extra silence after part i (a script <break>); after the last part it is trailing silence.
    `lead_ms` is silence before the first part. All parts must share channels, sample width and rate.
    """
    if not parts:
        raise ValueError("no audio parts")
    pauses = pauses_ms if pauses_ms is not None else [0] * len(parts)
    if len(pauses) != len(parts):
        raise ValueError("one pause per audio part")
    spans: list[tuple[int, int]] = []
    with wave.open(str(parts[0]), "rb") as first:
        params = first.getparams()
    frame_bytes = params.sampwidth * params.nchannels

    def silence(ms: int) -> bytes:
        return b"\x00" * (frame_bytes * (params.framerate * ms // 1000))

    cursor_frames = 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_path), "wb") as out:
        out.setnchannels(params.nchannels)
        out.setsampwidth(params.sampwidth)
        out.setframerate(params.framerate)
        if lead_ms:
            out.writeframes(lead := silence(lead_ms))
            cursor_frames += len(lead) // frame_bytes
        for i, part in enumerate(parts):
            with wave.open(str(part), "rb") as w:
                if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (
                    params.nchannels,
                    params.sampwidth,
                    params.framerate,
                ):
                    raise ValueError(f"audio part {part.name} has a different format")
                frames = w.readframes(w.getnframes())
                n = w.getnframes()
            start = round(cursor_frames * 1000 / params.framerate)
            spans.append((start, round(n * 1000 / params.framerate)))
            out.writeframes(frames)
            cursor_frames += n
            gap = (gap_ms if i < len(parts) - 1 else 0) + pauses[i]
            if gap:
                out.writeframes(pad := silence(gap))
                cursor_frames += len(pad) // frame_bytes
    return spans
