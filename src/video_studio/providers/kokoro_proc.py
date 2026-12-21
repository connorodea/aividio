"""Kokoro TTS driven through a subprocess so no GPL-licensed engine code is imported here."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from video_studio.providers.base import ProviderError

_STDERR_CHARS = 300
_STDOUT_CHARS = 200


class KokoroProcessTTS:
    """TTSProvider that runs the kokoro engine out-of-process.

    Sidecar contract: one JSON request on stdin, one JSON status object as the
    last line of stdout — {"ok": true} on success, otherwise at least
    {"ok": false, "retryable": bool} and optionally "error".
    """

    name = "kokoro"

    def __init__(
        self,
        command: list[str],
        model: Path,
        voices: Path,
        voice: str = "af_heart",
        speed: float = 1.0,
        lang: str = "en-us",
        sample_rate: int = 22050,
        timeout_s: int = 120,
    ) -> None:
        self._command = list(command)
        self._model = Path(model)
        self._voices = Path(voices)
        self._voice = voice
        self._speed = speed
        self._lang = lang
        self._sample_rate = sample_rate
        self._timeout_s = timeout_s

    @property
    def voice(self) -> str:
        return self._voice

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def lang(self) -> str:
        return self._lang

    def synthesize(self, text: str, out_path: Path) -> Path:
        if not text.strip():
            raise ProviderError("kokoro: refusing to synthesize empty text", retryable=False)

        out_file = Path(out_path)
        if not out_file.is_absolute():
            out_file = Path.cwd() / out_file
        out_file.parent.mkdir(parents=True, exist_ok=True)

        request = {
            "text": text,
            "out": str(out_file),
            "voice": self._voice,
            "speed": self._speed,
            "lang": self._lang,
            "model": str(self._model),
            "voices": str(self._voices),
            "sample_rate": self._sample_rate,
        }

        # The phonemizer copies libespeak-ng into a fresh temp dir on every start and never removes it; give each
        # run its own TMPDIR and delete it, so a long-lived worker's /tmp (a size-capped tmpfs) does not fill up.
        try:
            with tempfile.TemporaryDirectory(prefix="kokoro-") as scratch:
                proc = subprocess.run(
                    self._command,
                    input=json.dumps(request),
                    capture_output=True,
                    text=True,
                    timeout=self._timeout_s,
                    env={**os.environ, "TMPDIR": scratch},
                )
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(f"kokoro sidecar timed out after {self._timeout_s}s", retryable=True) from exc
        except OSError as exc:
            raise ProviderError(f"kokoro sidecar could not be started: {exc}", retryable=False) from exc

        # A parseable status line outranks the exit code: the sidecar may exit
        # non-zero while still reporting a well-defined, retryable failure.
        last_line, status = _last_status(proc.stdout)
        if status is None:
            raise ProviderError(
                f"kokoro sidecar did not report a JSON status (exit={proc.returncode}) "
                f"stdout={last_line[:_STDOUT_CHARS]!r} stderr={_tail(proc.stderr, _STDERR_CHARS)!r}",
                retryable=False,
            )

        if not status.get("ok"):
            raise ProviderError(
                f"kokoro sidecar failed: {status.get('error') or status}",
                retryable=bool(status.get("retryable")),
            )

        if not out_file.is_file() or out_file.stat().st_size == 0:
            raise ProviderError(
                f"kokoro sidecar reported ok but WAV is missing or empty: {out_file} "
                f"stderr={_tail(proc.stderr, _STDERR_CHARS)!r}",
                retryable=False,
            )
        return out_file


def _last_status(stdout: str) -> tuple[str, dict | None]:
    lines = [line for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        return "", None
    last = lines[-1]
    try:
        parsed = json.loads(last)
    except json.JSONDecodeError:
        return last, None
    return (last, parsed) if isinstance(parsed, dict) else (last, None)


def _tail(text: str, limit: int) -> str:
    return (text or "").strip()[-limit:]
