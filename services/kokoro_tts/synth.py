#!/usr/bin/env python3
"""Kokoro TTS sidecar for video_studio.

Reads one JSON request from stdin, synthesizes speech with kokoro-onnx and
writes a 16-bit mono PCM WAV atomically. stdout carries exactly one JSON
result line; anything the engine prints is rerouted to stderr. Isolating the
GPL-3 dependency chain (kokoro-onnx -> phonemizer) in a separate process
keeps the main application free of GPL imports.
"""

import contextlib
import json
import math
import os
import sys
import tempfile
import wave

MAX_TEXT_CHARS = 2000
NATIVE_RATE = 24000
MIN_SPEED = 0.25
MAX_SPEED = 4.0
MIN_RATE = 8000
MAX_RATE = 192000


class InputError(ValueError):
    """Invalid request; an identical retry cannot succeed."""


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def _fail(message: str, retryable: bool) -> int:
    _emit({"ok": False, "error": message, "retryable": retryable})
    return 1


@contextlib.contextmanager
def _stdout_to_stderr():
    # The parent parses stdout as a single JSON line, while kokoro-onnx and
    # phonemizer may write to it; redirecting fd 1 (not merely sys.stdout)
    # also covers output from native extensions.
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        yield
    finally:
        try:
            sys.stdout.flush()
        except OSError:
            pass
        os.dup2(saved, 1)
        os.close(saved)


def _existing_file(req: dict, key: str) -> str:
    path = req.get(key)
    if not isinstance(path, str) or not path:
        raise InputError(f"{key} must be a non-empty string")
    if not os.path.isabs(path):
        raise InputError(f"{key} must be an absolute path")
    if not os.path.isfile(path):
        raise InputError(f"{key} file not found: {path}")
    return path


def _validate(req) -> dict:
    if not isinstance(req, dict):
        raise InputError("request must be a JSON object")
    text = req.get("text")
    if not isinstance(text, str) or not text.strip():
        raise InputError("text must be a non-empty string")
    if len(text) > MAX_TEXT_CHARS:
        raise InputError(f"text must not exceed {MAX_TEXT_CHARS} characters")
    out = req.get("out")
    if not isinstance(out, str) or not out:
        raise InputError("out must be a non-empty string")
    if not os.path.isabs(out):
        raise InputError("out must be an absolute path")
    out_dir = os.path.dirname(out)
    if not out_dir or not os.path.isdir(out_dir):
        raise InputError(f"directory for out does not exist: {out_dir or out}")
    voice = req.get("voice", "af_heart")
    if not isinstance(voice, str) or not voice:
        raise InputError("voice must be a non-empty string")
    speed = req.get("speed", 1.0)
    if isinstance(speed, bool) or not isinstance(speed, (int, float)):
        raise InputError("speed must be a number")
    if not math.isfinite(speed) or not MIN_SPEED <= speed <= MAX_SPEED:
        raise InputError(f"speed must be a finite number in [{MIN_SPEED}, {MAX_SPEED}]")
    lang = req.get("lang", "en-us")
    if not isinstance(lang, str) or not lang:
        raise InputError("lang must be a non-empty string")
    rate = req.get("sample_rate", NATIVE_RATE)
    if isinstance(rate, bool) or not isinstance(rate, int):
        raise InputError("sample_rate must be an integer")
    if not MIN_RATE <= rate <= MAX_RATE:
        raise InputError(f"sample_rate must be in [{MIN_RATE}, {MAX_RATE}] Hz")
    return {
        "text": text,
        "out": out,
        "voice": voice,
        "speed": float(speed),
        "lang": lang,
        "sample_rate": rate,
        "model": _existing_file(req, "model"),
        "voices": _existing_file(req, "voices"),
    }


def _resample(samples, src_rate: int, dst_rate: int):
    import numpy as np

    if src_rate == dst_rate:
        return np.asarray(samples, dtype=np.float32)
    count = int(samples.size)
    n_out = max(1, int(round(count * dst_rate / src_rate)))
    source_x = np.arange(count, dtype=np.float64)
    target_x = np.linspace(0.0, count - 1, n_out)
    return np.interp(target_x, source_x, samples.astype(np.float64)).astype(np.float32)


def _encode_pcm16(samples) -> bytes:
    import numpy as np

    clipped = np.clip(samples, -1.0, 1.0)
    return np.round(clipped * 32767.0).astype("<i2").tobytes()


def _write_wav_atomic(out_path: str, pcm: bytes, rate: int) -> None:
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(out_path), prefix=".kokoro-tts-", suffix=".wav.tmp"
    )
    os.close(fd)
    try:
        with wave.open(tmp, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(pcm)
        os.replace(tmp, out_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _synthesize(job: dict) -> dict:
    # numpy and kokoro_onnx are imported lazily so a broken environment is
    # reported as a JSON error line instead of an import traceback.
    with _stdout_to_stderr():
        import numpy as np
        from kokoro_onnx import Kokoro

        engine = Kokoro(job["model"], job["voices"])
        raw, rate = engine.create(
            job["text"], voice=job["voice"], speed=job["speed"], lang=job["lang"]
        )
    samples = np.asarray(raw, dtype=np.float32).reshape(-1)
    if samples.size == 0 or not np.isfinite(samples).all():
        raise InputError("synthesis produced no usable audio samples")
    samples = _resample(samples, int(rate), job["sample_rate"])
    pcm = _encode_pcm16(samples)
    _write_wav_atomic(job["out"], pcm, job["sample_rate"])
    return {
        "ok": True,
        "frames": len(pcm) // 2,
        "sample_rate": job["sample_rate"],
    }


def main() -> int:
    try:
        raw = sys.stdin.buffer.read()
    except OSError as exc:
        return _fail(f"failed to read stdin: {exc}", retryable=False)
    try:
        req = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        return _fail(f"invalid JSON request: {exc}", retryable=False)
    try:
        result = _synthesize(_validate(req))
    except InputError as exc:
        return _fail(str(exc), retryable=False)
    except (KeyError, ValueError) as exc:
        return _fail(f"engine rejected the request: {exc}", retryable=False)
    except (OSError, MemoryError) as exc:
        return _fail(f"{type(exc).__name__}: {exc}", retryable=True)
    except Exception as exc:
        return _fail(f"{type(exc).__name__}: {exc}", retryable=True)
    _emit(result)
    return 0


if __name__ == "__main__":
    try:
        status = main()
        sys.stdout.flush()
    except BrokenPipeError:
        status = 1
    sys.stderr.flush()
    os._exit(status)
