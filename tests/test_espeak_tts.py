"""EspeakTTS writes its audio wherever the job asks, however long the path."""

import shutil
import subprocess
from unittest import mock

import pytest

from video_studio.audio import wav_duration_ms
from video_studio.providers.base import ProviderError
from video_studio.providers.offline import EspeakTTS

needs_espeak = pytest.mark.skipif(not shutil.which("espeak-ng"), reason="espeak-ng not installed")


@needs_espeak
def test_writes_to_a_path_longer_than_espeak_accepts(tmp_path):
    # espeak-ng 1.52 cannot open a -w path of about 200 characters or more, yet exits 0.
    # macOS pytest temp dirs plus tenants/<uuid>/jobs/<uuid>/audio/ go past that.
    deep = tmp_path / ("d" * 60) / ("e" * 60) / ("f" * 60) / "audio"
    out = deep / "line_00.wav"
    assert len(str(out)) > 200
    assert EspeakTTS().synthesize("How bees make honey.", out) == out
    assert wav_duration_ms(out) > 0


@needs_espeak
def test_short_path_still_works(tmp_path):
    out = tmp_path / "line_00.wav"
    EspeakTTS().synthesize("Hello.", out)
    assert wav_duration_ms(out) > 0


def test_exit_zero_with_no_audio_is_an_error(tmp_path):
    tts = EspeakTTS()
    tts.binary = "/usr/bin/espeak-ng"
    done = subprocess.CompletedProcess([], 0, b"", b"Can't write to: x")
    with mock.patch("video_studio.providers.offline.subprocess.run", return_value=done):
        with pytest.raises(ProviderError, match="no audio"):
            tts.synthesize("Hello.", tmp_path / "line_00.wav")
    assert not (tmp_path / "line_00.wav").exists()
