"""WAV checks shared by the speech providers: fix streamed sizes, then validate 16-bit audio before saving."""

import io
import os
import tempfile
import wave
from pathlib import Path

from video_studio.providers.base import ProviderError

STREAMED_DATA_SIZE = 0xFFFFFF00
STREAMED_RIFF_SIZE = (STREAMED_DATA_SIZE + 36) & 0xFFFFFFFF  # 0xFFFFFF24


def normalize_streamed_wav(data: bytearray) -> bytearray:
    """Rewrite a streaming provider's placeholder sizes in a canonical 44-byte header.

    Only the exact observed sentinel pair is touched. Any other header is returned
    unchanged so the normal wave validation still applies.
    """
    if len(data) < 44 or bytes(data[12:16]) != b"fmt " or bytes(data[36:40]) != b"data":
        return data
    riff_size = int.from_bytes(data[4:8], "little")
    data_size = int.from_bytes(data[40:44], "little")
    if (riff_size, data_size) != (STREAMED_RIFF_SIZE, STREAMED_DATA_SIZE):
        return data

    pcm_len = len(data) - 44
    if pcm_len == 0 or pcm_len % 2:
        raise ValueError("empty or odd-length streamed PCM")

    out = bytearray(data)
    out[4:8] = (36 + pcm_len).to_bytes(4, "little")
    out[40:44] = pcm_len.to_bytes(4, "little")
    return out


def find_data_chunk(data: bytes) -> tuple[int, int] | None:
    """Return (offset, declared_size) of the first 'data' chunk, or None."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = bytes(data[offset : offset + 4])
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        if chunk_id == b"data":
            return offset, size
        offset += 8 + size + (size & 1)
    return None


def save_wav_response(data: bytearray, out_path: Path, label: str, *, rate: int = 24000) -> Path:
    """Check a mono 16-bit WAV at `rate` and write it atomically to `out_path`. `label` names the service in errors."""
    try:
        data = normalize_streamed_wav(data)
        with wave.open(io.BytesIO(data), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, rate):
                raise ValueError("unexpected WAV format")
            frame_count = audio.getnframes()
            frames = audio.readframes(frame_count)
            if frame_count == 0 or len(frames) != frame_count * 2:
                raise ValueError("empty or truncated WAV")
        found = find_data_chunk(data)
        if found is None or found[1] != frame_count * 2:
            raise ValueError("declared data size is odd or mismatched")
    except (wave.Error, EOFError, ValueError) as exc:
        raise ProviderError(f"{label}: invalid WAV response", retryable=False) from exc

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=out_path.parent, prefix=".speech-", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, out_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return out_path
