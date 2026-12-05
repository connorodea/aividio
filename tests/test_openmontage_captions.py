import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "export_openmontage_captions.py"


def export(tmp_path, words):
    transcript = tmp_path / "transcript.json"
    transcript.write_text(json.dumps({"words": words}), encoding="utf-8")
    return subprocess.run([sys.executable, SCRIPT, transcript], capture_output=True, text=True)


def test_export_preserves_turns_gaps_and_unicode(tmp_path):
    words = [
        {"text": "Café", "speaker": 0, "start_ms": 39, "end_ms": 131},
        {"text": "noir.", "speaker": 0, "start_ms": 154, "end_ms": 477},
        {"text": "Sí.", "speaker": 1, "start_ms": 2013, "end_ms": 3019},
    ]
    result = export(tmp_path, words)
    assert result.returncode == 0, result.stderr
    request = json.loads(result.stdout)
    segments = request["segments"]
    assert request["format"] == "json"
    assert request["max_words_per_cue"] == 1
    assert [segment["speaker"] for segment in segments] == [0, 1]
    assert [(s["text"], s["start"], s["end"]) for s in segments] == [
        ("Café noir.", 0.039, 0.477),
        ("Sí.", 2.013, 3.019),
    ]
    assert [w for segment in segments for w in segment["words"]] == [
        {"word": row["text"], "start": row["start_ms"] / 1000, "end": row["end_ms"] / 1000} for row in words
    ]


@pytest.mark.parametrize("start,end", [(True, 1), (3, 3), (-1, 8), (0.2, 3)])
def test_export_rejects_invalid_word_timing(tmp_path, start, end):
    result = export(tmp_path, [{"text": "bad", "start_ms": start, "end_ms": end}])
    assert result.returncode == 2
    assert not result.stdout
    assert "word 0" in result.stderr


def test_empty_transcript(tmp_path):
    result = export(tmp_path, [])
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"segments": [], "format": "json", "max_words_per_cue": 1}


def test_export_rejects_an_overlapping_word_even_across_speakers(tmp_path):
    result = export(
        tmp_path,
        [
            {"text": "A", "speaker": 0, "start_ms": 0, "end_ms": 500},
            {"text": "B", "speaker": 1, "start_ms": 100, "end_ms": 200},
        ],
    )
    assert result.returncode == 2
    assert not result.stdout
    assert "word 1 overlaps" in result.stderr


def test_source_project_transcript_requires_edited_timeline(tmp_path):
    path = tmp_path / "transcript.json"
    path.write_text(json.dumps({"edited": False, "words": []}))
    result = subprocess.run([sys.executable, SCRIPT, path], capture_output=True, text=True)
    assert result.returncode == 2
    assert "edited=true" in result.stderr


def test_edited_project_preserves_play_order_and_adjacent_ms(tmp_path):
    from video_studio.edit_ops import Edl, Segment, Word
    from video_studio.studio.transcript import Transcript, render

    transcript = Transcript((Word("first", 1, 2), Word("last", 1100, 1200)))
    edl = Edl(2000, (Segment(1000, 2000, 0), Segment(0, 1000, 1000)), ())
    body, _ = render(transcript, "json", edl)
    path = tmp_path / "timeline.json"
    path.write_text(body)
    result = subprocess.run([sys.executable, SCRIPT, path], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["segments"][0]["words"] == [
        {"word": "last", "start": 0.1, "end": 0.2},
        {"word": "first", "start": 1.001, "end": 1.002},
    ]
