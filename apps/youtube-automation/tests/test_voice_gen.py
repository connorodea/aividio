from __future__ import annotations

from pathlib import Path

import pytest

import voice_gen as vg


class TestSplitForTts:
    def test_short_text_single_chunk(self):
        assert vg._split_for_tts("Hello world.") == ["Hello world."]

    def test_sentences_packed_under_limit(self):
        # Both sentences fit comfortably -> one chunk.
        assert vg._split_for_tts("One. Two.") == ["One. Two."]

    def test_splits_when_exceeding_max(self):
        chunks = vg._split_for_tts("AAAA. BBBB. CCCC.", max_chars=8)
        assert len(chunks) == 3
        assert all(len(c) <= 8 for c in chunks)

    def test_long_single_sentence_split_on_commas(self):
        chunks = vg._split_for_tts("aa, bb, cc, dd.", max_chars=6)
        assert len(chunks) >= 2
        assert all(len(c) <= 6 for c in chunks)
        # content preserved (order + tokens)
        joined = " ".join(chunks)
        for tok in ("aa", "bb", "cc", "dd"):
            assert tok in joined

    def test_empty_text(self):
        assert vg._split_for_tts("") == []


class TestRenderChapterDispatch:
    @pytest.mark.parametrize("provider,fn", [
        ("deepgram", "tts_deepgram"),
        ("elevenlabs", "tts_elevenlabs"),
        ("kokoro", "tts_kokoro"),
        ("piper", "tts_piper"),
        ("say", "tts_say"),
    ])
    def test_dispatches_to_provider(self, mocker, provider, fn):
        stub = mocker.patch.object(vg, fn)
        vg.render_chapter(provider, "hello", "voice-x", Path("/tmp/out.wav"))
        stub.assert_called_once_with("hello", "voice-x", Path("/tmp/out.wav"))

    def test_unknown_provider_raises(self):
        with pytest.raises(SystemExit):
            vg.render_chapter("bogus", "t", "v", Path("/tmp/o.wav"))


class TestProbeDuration:
    def test_parses_float(self, mocker):
        mocker.patch.object(vg.subprocess, "check_output", return_value="3.5\n")
        assert vg.probe_duration(Path("x.mp3")) == 3.5

    def test_empty_output_is_zero(self, mocker):
        mocker.patch.object(vg.subprocess, "check_output", return_value="")
        assert vg.probe_duration(Path("x.mp3")) == 0.0


class TestTtsDeepgram:
    def test_requires_api_key(self, mocker):
        mocker.patch.dict("os.environ", {}, clear=True)
        with pytest.raises(SystemExit):
            vg.tts_deepgram("hello", "aura-orion-en", Path("/tmp/o.wav"))

    def test_single_chunk_writes_output(self, mocker, tmp_path):
        mocker.patch.dict("os.environ", {"DEEPGRAM_API_KEY": "k"}, clear=False)
        # one short chunk -> one HTTP call, then shutil.move to out
        resp = mocker.MagicMock()
        resp.read.return_value = b"RIFFfakewav"
        resp.__enter__ = lambda s: resp
        resp.__exit__ = lambda *a: False
        mocker.patch.object(vg.urllib.request, "urlopen", return_value=resp)
        out = tmp_path / "out.wav"
        vg.tts_deepgram("hello there", "aura-orion-en", out)
        assert out.exists()
