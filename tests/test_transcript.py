import pytest

from video_studio import edit_ops as eo
from video_studio.storage import available_downloads
from video_studio.transcript import build_transcript


def _words():
    return [eo.Word("hi", 0, 300), eo.Word("there", 300, 600), eo.Word("hello", 700, 1000), eo.Word("bye", 1000, 1300)]


def test_turns_group_consecutive_words_of_one_speaker():
    t = build_transcript("en", _words(), [0, 0, 1, 0])
    assert t["speakers"] == 2 and t["language"] == "en"
    assert [(x["speaker"], x["text"], x["start_ms"], x["end_ms"]) for x in t["turns"]] == [
        (0, "hi there", 0, 600),
        (1, "hello", 700, 1000),
        (0, "bye", 1000, 1300),
    ]
    assert t["words"][2] == {"text": "hello", "start_ms": 700, "end_ms": 1000, "speaker": 1}


def test_without_labels_everything_is_speaker_zero():
    t = build_transcript(None, _words())
    assert t["speakers"] == 1 and len(t["turns"]) == 1 and t["turns"][0]["text"] == "hi there hello bye"


def test_label_count_must_match_word_count():
    with pytest.raises(ValueError):
        build_transcript("en", _words(), [0, 1])


def test_empty_transcript_has_no_speakers_or_turns():
    assert build_transcript("en", [], []) == {"language": "en", "speakers": 0, "words": [], "turns": []}


def test_remap_words_indexed_keeps_source_indices_after_a_cut():
    words = _words()
    kept = eo.Edl(
        1300,
        (eo.Segment(0, 300, 0), eo.Segment(700, 1300, 300)),
        (),
    )
    pairs = eo.remap_words_indexed(kept, words)
    assert [i for i, _ in pairs] == [0, 2, 3]
    assert [w for _, w in pairs] == eo.remap_words(kept, words)


def test_transcript_and_captions_vtt_are_downloadable_when_produced(tmp_path):
    assert "transcript.json" not in available_downloads(tmp_path)
    (tmp_path / "transcript.json").write_text("{}")
    (tmp_path / "captions.vtt").write_text("WEBVTT\n")
    assert {"transcript.json", "captions.vtt"} <= set(available_downloads(tmp_path))
