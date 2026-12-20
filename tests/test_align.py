"""Tests for word-level caption alignment (src/video_studio/align.py)."""

import sys
from types import SimpleNamespace

import pytest

from video_studio import align
from video_studio.captions import Cue


class FakeWhisperWord:
    """Attribute-compatible with faster-whisper words (.word/.start/.end, seconds)."""

    def __init__(self, word, start, end):
        self.word = word
        self.start = start
        self.end = end


class FakeSegment:
    def __init__(self, words):
        self.words = words


class FakeWhisperModel:
    """Stands in for faster_whisper.WhisperModel; records transcribe() calls."""

    def __init__(self, segment_groups):
        self.segment_groups = segment_groups
        self.transcribe_calls = []

    def transcribe(
        self, path, language=None, word_timestamps=None, vad_filter=None, beam_size=None, temperature=None, **_extra
    ):
        self.transcribe_calls.append(
            {
                "path": path,
                "language": language,
                "word_timestamps": word_timestamps,
                "vad_filter": vad_filter,
                "beam_size": beam_size,
                "temperature": temperature,
            }
        )
        segments = iter([FakeSegment(list(group)) for group in self.segment_groups])
        return segments, SimpleNamespace(language=language)


class RecordingFactory:
    """Records the (model_size, device, compute_type) arguments it is called with."""

    def __init__(self, model):
        self.model = model
        self.calls = []

    def __call__(self, model_size="small", device="cpu", compute_type="int8", **_extra):
        self.calls.append((model_size, device, compute_type))
        return self.model


def make_aligner(segment_groups, **init_kwargs):
    model = FakeWhisperModel(segment_groups)
    factory = RecordingFactory(model)
    return align.WhisperAligner(model_factory=factory, **init_kwargs), model, factory


def triples(cues):
    return [(cue.text, cue.start_ms, cue.duration_ms) for cue in cues]


def test_words_flattens_segments_strips_and_converts_to_ms(tmp_path):
    wav = tmp_path / "narration.wav"
    wav.write_bytes(b"riff")
    groups = [
        [FakeWhisperWord(" The", 0.0, 0.5), FakeWhisperWord("quick", 0.5, 1.0)],
        [FakeWhisperWord("", 1.0, 1.25), FakeWhisperWord("   ", 1.25, 1.5), FakeWhisperWord("fox.", 1.5, 2.0)],
    ]
    aligner, model, factory = make_aligner(groups)
    words = aligner.words(wav, language="en")
    assert [(w.text, w.start_ms, w.end_ms) for w in words] == [
        ("The", 0, 500),
        ("quick", 500, 1000),
        ("fox.", 1500, 2000),
    ]
    assert factory.calls == [("small", "cpu", "int8")]
    assert model.transcribe_calls == [
        {
            "path": str(wav),
            "language": "en",
            "word_timestamps": True,
            "vad_filter": False,
            "beam_size": 1,
            "temperature": 0.0,
        }
    ]


def test_words_sorts_output_and_clamps_overlapping_timestamps(tmp_path):
    wav = tmp_path / "messy.wav"
    wav.write_bytes(b"riff")
    aligner, _, _ = make_aligner(
        [
            [FakeWhisperWord("world", 1.0, 1.5), FakeWhisperWord("tail", 2.0, 2.5)],
            [FakeWhisperWord("hello", 0.0, 1.25)],
            [FakeWhisperWord("bye", 1.4, 2.0)],
        ]
    )
    words = aligner.words(wav)
    assert [(w.text, w.start_ms, w.end_ms) for w in words] == [
        ("hello", 0, 1250),
        ("world", 1250, 1500),
        ("bye", 1500, 2000),
        ("tail", 2000, 2500),
    ]
    assert all(a.end_ms <= b.start_ms for a, b in zip(words, words[1:], strict=False))


def test_whisper_words_cannot_start_in_leading_silence_or_end_after_audio(tmp_path):
    import wave

    wav = tmp_path / "speech.wav"
    with wave.open(str(wav), "wb") as track:
        track.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        track.writeframes(b"\0\0" * 24_000 + b"\0\x10" * 8_000 + b"\0\0" * 16_000)
    aligner, _, _ = make_aligner(
        [
            [
                FakeWhisperWord("early", 0.3, 0.6),
                FakeWhisperWord("hello", 1.2, 1.75),
                FakeWhisperWord("world", 1.75, 2.4),
                FakeWhisperWord("late", 2.5, 2.7),
            ]
        ]
    )
    assert aligner.words(wav) == [align.Word("hello", 1500, 1750), align.Word("world", 1750, 2000)]


def test_quiet_word_sets_the_leading_bound_before_a_louder_word(tmp_path):
    import wave

    wav = tmp_path / "quiet.wav"
    with wave.open(str(wav), "wb") as track:
        track.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        quiet = (16).to_bytes(2, "little", signed=True) * 4000
        louder = (328).to_bytes(2, "little", signed=True) * 4000
        track.writeframes(b"\0\0" * 8000 + quiet + louder)
    aligner, _, _ = make_aligner(
        [
            [
                FakeWhisperWord("soft", 0.4, 0.74),
                FakeWhisperWord("voice", 0.75, 1.02),
            ]
        ]
    )
    assert aligner.words(wav) == [align.Word("soft", 500, 740), align.Word("voice", 750, 1000)]


def test_silent_wav_does_not_load_the_speech_model(tmp_path):
    import wave

    wav = tmp_path / "silence.wav"
    with wave.open(str(wav), "wb") as track:
        track.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        track.writeframes(b"\0\0" * 16000)
    aligner, _, factory = make_aligner([])
    assert aligner.words(wav, language=None) == []
    assert aligner.language is None
    assert factory.calls == []


def test_model_loaded_once_and_language_forwarded(tmp_path):
    one = tmp_path / "one.wav"
    two = tmp_path / "two.wav"
    one.write_bytes(b"riff")
    two.write_bytes(b"riff")
    aligner, model, factory = make_aligner([[FakeWhisperWord("bonjour", 0.0, 0.25)]])
    first = aligner.words(one)
    second = aligner.words(two, language="fr")
    assert first == [align.Word(text="bonjour", start_ms=0, end_ms=250)]
    assert second == first
    assert factory.calls == [("small", "cpu", "int8")]
    assert [call["path"] for call in model.transcribe_calls] == [str(one), str(two)]
    assert model.transcribe_calls[1]["language"] == "fr"


def test_model_factory_receives_configuration(tmp_path):
    wav = tmp_path / "clip.wav"
    wav.write_bytes(b"riff")
    aligner, _, factory = make_aligner(
        [[FakeWhisperWord("hi", 0.0, 0.5)]],
        model_size="base",
        device="cuda",
        compute_type="float16",
    )
    aligner.words(wav)
    assert factory.calls == [("base", "cuda", "float16")]


def test_default_factory_uses_faster_whisper(monkeypatch):
    created = []

    class StubModel:
        def transcribe(self, path, language=None, **_extra):
            return iter([FakeSegment([FakeWhisperWord(" ok ", 0.0, 0.5)])]), SimpleNamespace()

    def whisper_model(model_size, device, compute_type):
        created.append((model_size, device, compute_type))
        return StubModel()

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=whisper_model))
    aligner = align.WhisperAligner()
    words = aligner.words("clip.wav", language="en")
    assert created == [("small", "cpu", "int8")]
    assert [(w.text, w.start_ms, w.end_ms) for w in words] == [("ok", 0, 500)]


def test_recognized_words_keep_timings_when_script_inserts_and_replaces():
    words = [
        align.Word("hello", 300, 450),
        align.Word("world", 500, 680),
        align.Word("yes", 740, 990),
        align.Word("today", 1100, 1250),
    ]
    cues = align.align_cues(["Hello unseen world. No today!"], [(0, 2000)], words, 2)
    assert triples(cues) == [("Hello world.", 300, 380), ("yes today!", 740, 510)]
    assert cues[1].words == (("yes", 740, 990), ("today!", 1100, 1250))


def test_cues_end_at_last_spoken_word_and_do_not_bridge_a_long_pause():
    words = [
        align.Word("alpha", 1000, 1400),
        align.Word("beta", 2400, 2650),
        align.Word("gamma", 2800, 3000),
    ]
    cues = align.align_cues(["Alpha beta gamma."], [(1000, 4000)], words, 3)
    assert triples(cues) == [("Alpha", 1000, 400), ("beta gamma.", 2400, 600)]


def test_max_words_caps_words_per_cue():
    sentence = "big red dog runs fast today right now"
    words = [
        align.Word("big", 1000, 1200),
        align.Word("red", 1200, 1400),
        align.Word("dog", 1400, 1600),
        align.Word("runs", 1600, 1800),
        align.Word("fast", 1800, 2000),
        align.Word("today", 2000, 2200),
        align.Word("right", 2200, 2400),
        align.Word("now", 2400, 2600),
    ]
    cues = align.align_cues([sentence], [(1000, 3000)], words, 3)
    assert triples(cues) == [
        ("big red dog", 1000, 600),
        ("runs fast today", 1600, 600),
        ("right now", 2200, 400),
    ]
    assert all(len(cue.text.split()) <= 3 for cue in cues)


def test_span_selects_by_word_midpoint_and_clamps_to_span():
    words = [
        align.Word("erly", 500, 900),  # midpoint 700 falls before the span
        align.Word("hello", 900, 1300),  # midpoint 1100 inside; starts before the span
        align.Word("there", 2000, 2400),
        align.Word("friend", 2900, 4000),
        align.Word("late", 3900, 4300),  # midpoint 4100 falls past the span
    ]
    cues = align.align_cues(["hello there friend"], [(1000, 4000)], words, 2)
    assert triples(cues) == [
        ("hello there", 1000, 1400),  # start clamped up to the span start
        ("friend", 2900, 1100),
    ]


def test_span_without_recognized_words_has_no_captions():
    sentences = ["nothing was heard here", "we have words now"]
    spans = [(0, 2000), (2000, 4000)]
    words = [
        align.Word("we", 2000, 2250),
        align.Word("have", 2250, 2500),
        align.Word("words", 2500, 2750),
        align.Word("now", 2750, 3000),
    ]
    cues = align.align_cues(sentences, spans, words, 2)
    assert all(isinstance(cue, Cue) for cue in cues)
    assert triples(cues) == [
        ("we have", 2000, 500),
        ("words now", 2500, 500),
    ]


def test_alignment_end_to_end_from_whisper_words(tmp_path):
    sentences = [
        "pack my box with five cans",
        "the dogs bark loudly",
        "silence fell over the crowd",
    ]
    spans = [(0, 2000), (2000, 4000), (4000, 6000)]
    groups = [
        [
            FakeWhisperWord("pack", 0.0, 0.25),
            FakeWhisperWord("my", 0.25, 0.5),
            FakeWhisperWord("box", 0.5, 0.75),
            FakeWhisperWord("with", 0.75, 1.0),
            FakeWhisperWord("five", 1.0, 1.25),
            FakeWhisperWord("cans", 1.25, 1.5),
        ],
        [
            FakeWhisperWord("the", 2.0, 2.25),
            FakeWhisperWord("dogs", 2.25, 2.5),
            FakeWhisperWord("bark", 2.5, 2.75),
            FakeWhisperWord("loudly", 2.75, 3.0),
        ],
    ]
    wav = tmp_path / "story.wav"
    wav.write_bytes(b"riff")
    aligner, _, _ = make_aligner(groups)
    cues = align.align_cues(sentences, spans, aligner.words(wav), 2)
    expected = [
        ("pack my", 0, 500),
        ("box with", 500, 500),
        ("five cans", 1000, 500),
        ("the dogs", 2000, 500),
        ("bark loudly", 2500, 500),
    ]
    assert triples(cues) == expected


def test_unmatched_speech_uses_its_original_timing_and_text():
    words = [
        align.Word("We", 1000, 1200),
        align.Word("saw", 1280, 1500),
        align.Word("a", 1500, 1600),
        align.Word("barn.", 2000, 2500),
    ]
    cues = align.align_cues(["We saw the big red barn."], [(1000, 3000)], words, 2)
    assert triples(cues) == [("We saw", 1000, 500), ("a barn.", 1500, 1000)]


def test_cues_stay_within_spans_and_never_overlap():
    sentences = [
        "the first part is short",
        "a brief pause",
        "edge case here",
        "final segment ends now",
    ]
    spans = [(0, 2000), (2600, 2700), (3000, 5000), (5000, 7000)]
    words = [
        align.Word("teh", 0, 400),
        align.Word("ferst", 500, 900),
        align.Word("part", 900, 1300),
        align.Word("iz", 1300, 1600),
        align.Word("short", 1600, 1900),
        align.Word("gap", 2750, 2950),  # midpoint 2850 belongs to no span
        align.Word("edge", 2950, 3150),  # starts before its span, midpoint inside
        align.Word("case", 3100, 3500),  # overlaps the previous word
        align.Word("here", 3700, 3900),
        align.Word("finul", 5000, 5400),
        align.Word("segmunt", 5300, 6000),  # overlaps the previous word
        align.Word("endz", 6100, 6500),
        align.Word("nao", 6600, 7100),  # ends past its span, midpoint inside
    ]
    cues = align.align_cues(sentences, spans, words, 2)
    assert len(cues) == 7
    assert all(cue.duration_ms >= 1 for cue in cues)
    for cue in cues:
        assert any(start <= cue.start_ms and cue.start_ms + cue.duration_ms <= end for start, end in spans)
    assert all(
        later.start_ms >= earlier.start_ms + earlier.duration_ms for earlier, later in zip(cues, cues[1:], strict=False)
    )
    assert "gap" not in " ".join(cue.text for cue in cues).split()


def test_words_stops_at_the_deadline(tmp_path):
    import time

    aligner, _model, _factory = make_aligner([[FakeWhisperWord("hi", 0.0, 0.4)]])
    with pytest.raises(TimeoutError):
        aligner.words(tmp_path / "a.mp3", deadline=time.monotonic() - 1)
    assert [w.text for w in aligner.words(tmp_path / "a.mp3", deadline=time.monotonic() + 60)] == ["hi"]
