"""Coverage for voice_gen's TTS providers + concat (all I/O mocked)."""
from __future__ import annotations

from pathlib import Path

import pytest

import voice_gen as vg


class TestElevenLabs:
    def test_missing_key_raises(self, mocker):
        mocker.patch.dict("os.environ", {}, clear=True)
        with pytest.raises(SystemExit):
            vg.tts_elevenlabs("hi", "voice", Path("/tmp/o.wav"))

    def test_writes_audio(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {"ELEVENLABS_API_KEY": "k"})
        resp = mocker.MagicMock()
        resp.read.return_value = b"audio-bytes"
        resp.__enter__ = lambda s: resp
        resp.__exit__ = lambda *a: False
        mocker.patch.object(vg.urllib.request, "urlopen", return_value=resp)
        out = tmp_path / "o.wav"
        vg.tts_elevenlabs("hi", "voice", out)
        assert out.read_bytes() == b"audio-bytes"


class TestPiper:
    def test_missing_binary_raises(self, mocker):
        mocker.patch.object(vg.shutil, "which", return_value=None)
        with pytest.raises(SystemExit):
            vg.tts_piper("hi", "model.onnx", Path("/tmp/o.wav"))

    def test_runs_piper(self, mocker, tmp_path):
        mocker.patch.object(vg.shutil, "which", return_value="/usr/bin/piper")
        run = mocker.patch.object(vg.subprocess, "run",
                                  return_value=mocker.Mock(returncode=0, stderr=""))
        vg.tts_piper("hi", "model.onnx", tmp_path / "o.wav")
        assert run.called


class TestSay:
    def test_missing_binary_raises(self, mocker):
        mocker.patch.object(vg.shutil, "which", return_value=None)
        with pytest.raises(SystemExit):
            vg.tts_say("hi", "Daniel", Path("/tmp/o.wav"))

    def test_runs_say_then_ffmpeg(self, mocker, tmp_path):
        mocker.patch.object(vg.shutil, "which", return_value="/usr/bin/say")
        run = mocker.patch.object(vg.subprocess, "run")
        vg.tts_say("hi", "", tmp_path / "o.wav")
        assert run.call_count == 2   # `say` then ffmpeg transcode


class TestKokoro:
    def test_import_error_raises_systemexit(self):
        # kokoro_onnx is not installed -> ImportError -> SystemExit
        with pytest.raises(SystemExit):
            vg.tts_kokoro("hi", "voice", Path("/tmp/o.wav"))


class TestConcatWithSilence:
    def test_single_part_concats(self, mocker, tmp_path):
        run = mocker.patch.object(vg.subprocess, "run")
        vg.concat_with_silence([tmp_path / "a.wav"], [], tmp_path / "out.mp3")
        assert run.called

    def test_inserts_silence_between_parts(self, mocker, tmp_path):
        run = mocker.patch.object(vg.subprocess, "run")
        parts = [tmp_path / "a.wav", tmp_path / "b.wav"]
        vg.concat_with_silence(parts, [500], tmp_path / "out.mp3")
        # >=1 silence-gen call + 1 concat call
        assert run.call_count >= 2
