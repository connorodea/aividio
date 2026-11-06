import uuid
import wave
from pathlib import Path

import pytest
from pydantic import ValidationError

from video_studio.audio import concat_wavs, wav_duration_ms
from video_studio.captions import Cue, chunk_words, cues_for_sentence, merge_short, srt_timestamp, to_srt, to_vtt
from video_studio.pipeline import plan_timeline
from video_studio.providers.base import Script
from video_studio.providers.offline import DeterministicScriptProvider, ProceduralMediaProvider
from video_studio.storage import SigningError, sign, verify
from video_studio.timeline import Timeline


def _wav(path: Path, ms: int, rate: int = 22050) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * (rate * ms // 1000))
    return path


def test_chunk_words_balanced():
    assert chunk_words("one two three four five") == ["one two three", "four five"]
    assert chunk_words("a b c d") == ["a b c d"]
    assert chunk_words("") == []


def test_cues_cover_sentence_exactly():
    cues = cues_for_sentence("Artificial intelligence is reshaping every industry today", 1000, 3000)
    assert cues[0].start_ms == 1000
    assert cues[-1].start_ms + cues[-1].duration_ms == 4000
    for a, b in zip(cues, cues[1:], strict=False):
        assert a.start_ms + a.duration_ms == b.start_ms


def test_merge_short_joins_adjacent_only():
    cues = [Cue("a", 0, 500), Cue("b", 500, 100), Cue("c", 900, 100)]
    merged = merge_short(cues)
    assert [c.text for c in merged] == ["a b", "c"]
    assert merged[0].duration_ms == 600


def test_srt_format():
    assert srt_timestamp(3_723_004) == "01:02:03,004"
    assert to_srt([Cue("Hi", 0, 1500)]) == "1\n00:00:00,000 --> 00:00:01,500\nHi\n"


def test_concat_wavs_spans(tmp_path):
    a, b = _wav(tmp_path / "a.wav", 1000), _wav(tmp_path / "b.wav", 500)
    spans = concat_wavs([a, b], tmp_path / "out.wav", gap_ms=250)
    assert spans == [(0, 1000), (1250, 500)]
    assert wav_duration_ms(tmp_path / "out.wav") == 1750


def test_concat_wavs_rejects_mixed_formats(tmp_path):
    a, b = _wav(tmp_path / "a.wav", 100, 22050), _wav(tmp_path / "b.wav", 100, 16000)
    with pytest.raises(ValueError, match="different format"):
        concat_wavs([a, b], tmp_path / "out.wav")


def test_deterministic_script_is_stable():
    p = DeterministicScriptProvider()
    assert p.generate("Why  sleep matters ") == p.generate("Why sleep matters")
    assert len(p.generate("Why sleep matters").sentences) >= 5


def test_procedural_media_is_reproducible(tmp_path):
    p = ProceduralMediaProvider()
    a = p.fetch("ocean", 1, tmp_path / "a", 108, 192)
    b = p.fetch("ocean", 1, tmp_path / "b", 108, 192)
    assert a.path.read_bytes() == b.path.read_bytes()
    assert a.provenance.source == "procedural"


def _media(n: int) -> list[dict]:
    return [
        {
            "path": f"m{i}.png",
            "kind": "image",
            "sha256": "0" * 64,
            "provenance": {"source": "procedural", "license": "generated"},
        }
        for i in range(n)
    ]


def test_plan_timeline_tiles_visuals_and_validates():
    s = Script("T", ["One two three.", "Four five six seven eight."], ["x"])
    tl = plan_timeline(s, _media(2), "audio/n.wav", "0" * 64, [(0, 1000), (1250, 2000)])
    vis = tl.visuals()
    assert vis[0].start_ms == 0 and vis[1].start_ms == 1250
    assert vis[-1].start_ms + vis[-1].duration_ms == tl.duration_ms
    assert tl.captions()[-1].start_ms + tl.captions()[-1].duration_ms == 3250
    Timeline.model_validate_json(tl.model_dump_json())


def test_timeline_rejects_unknown_asset_and_overrun():
    base = {
        "duration_ms": 1000,
        "assets": [],
        "items": [{"type": "visual", "asset_id": "nope", "start_ms": 0, "duration_ms": 1000}],
    }
    with pytest.raises(ValidationError, match="unknown asset"):
        Timeline.model_validate(base)
    base["items"] = [{"type": "caption", "text": "x", "start_ms": 900, "duration_ms": 200}]
    with pytest.raises(ValidationError, match="ends after"):
        Timeline.model_validate(base)


def test_signing_roundtrip_and_rejections():
    t, j = uuid.uuid4(), uuid.uuid4()
    tok = sign("s3cret", t, j, "output.mp4", 60, now=1000)
    assert verify("s3cret", tok, now=1030) == (t, j, "output.mp4")
    with pytest.raises(SigningError, match="expired"):
        verify("s3cret", tok, now=2000)
    with pytest.raises(SigningError, match="bad signature"):
        verify("other", tok, now=1030)
    payload, mac = tok.split(".")
    with pytest.raises(SigningError):
        verify("s3cret", payload[:-2] + "AA." + mac, now=1030)
    with pytest.raises(SigningError, match="not downloadable"):
        sign("s3cret", t, j, "../../etc/passwd", 60)
    with pytest.raises(SigningError, match="not configured"):
        sign("", t, j, "output.mp4", 60)


def test_to_vtt_has_header_dot_timestamps_and_escapes_markup():
    out = to_vtt([Cue("Fish & <chips>", 0, 1500), Cue("Next", 3_661_005, 500)])
    assert out == (
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nFish &amp; &lt;chips&gt;\n\n01:01:01.005 --> 01:01:01.505\nNext\n"
    )
    assert to_vtt([]) == "WEBVTT\n\n"
