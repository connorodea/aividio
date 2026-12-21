"""The bundled clipsmachine engine meets the contract the ClippingPro bridge relies on.

tests/test_clippingpro.py fakes the engine process; these tests check the real
engine: the script is installed where the bridge looks, it accepts the exact
flags the bridge passes, and the moments and captions it produces satisfy the
checks in ``clippingpro._collect``.
"""

from pathlib import Path

from clipsmachine import cli as engine_cli
from clipsmachine import highlights, subtitles
from clipsmachine.transcribe import Segment, Transcript, Word
from video_studio import clippingpro


def _transcript() -> Transcript:
    sentences = [
        "Welcome back to the show today.",
        "Why do most new creators quit so early?",
        "Because the first ninety days give you no feedback at all!",
        "So how do you beat it every single day?",
        "You pick one format and you repeat it without exception.",
        "The secret is boring consistency that nobody sees.",
        "Let me give you a real example from my channel.",
        "One clip changed everything for me overnight.",
    ]
    segments, t = [], 0.0
    for text in sentences:
        words = []
        for token in text.split():
            words.append(Word(t, t + 0.4, " " + token))
            t += 0.45
        segments.append(Segment(words[0].start, words[-1].end, text, words))
        t += 0.3
    return Transcript(segments=segments, language="en", duration=t)


def test_bundled_script_is_where_the_bridge_looks():
    command = Path(clippingpro._command())
    assert command.name.startswith("clipsmachine")
    assert command.is_file()


def test_engine_accepts_the_bridge_flags(tmp_path):
    argv = [
        "--output", str(tmp_path), "--num-clips", "3",
        "--min-duration", "8", "--max-duration", "18",
        "--model", "tiny", "--picker", "heuristic", "--", "https://example.org/a.mp4",
    ]  # fmt: skip
    args = engine_cli.build_parser().parse_args(argv)
    assert (args.output, args.num_clips, args.model, args.picker) == (str(tmp_path), 3, "tiny", "heuristic")
    assert (args.min_duration, args.max_duration) == (8, 18)
    assert args.source == "https://example.org/a.mp4"


def test_heuristic_picks_non_overlapping_clips_in_range():
    clips = highlights.pick_heuristic(_transcript(), n=3, min_dur=5, max_dur=12)
    assert clips
    for clip in clips:
        assert 5 <= clip.end - clip.start <= 12
    for left, right in zip(clips, clips[1:], strict=False):
        assert left.end <= right.start


def test_caption_cues_pass_the_bridge_checks():
    tx = _transcript()
    for clip in highlights.pick_heuristic(tx, n=3, min_dur=5, max_dur=12):
        cues = subtitles.clip_cues(tx.segments, clip.start, clip.end)
        assert cues
        # The bridge compares whole milliseconds, so check at that precision.
        length_ms = round((clip.end - clip.start) * 1000)
        ms = [(round(s * 1000), round(e * 1000), text) for s, e, text in cues]
        assert all(text.strip() and 0 <= s < e <= length_ms for s, e, text in ms)
        assert all(left[1] <= right[0] for left, right in zip(ms, ms[1:], strict=False))


def test_srt_round_trips_through_the_bridge_parser(tmp_path):
    tx = _transcript()
    clip = highlights.pick_heuristic(tx, n=1, min_dur=5, max_dur=12)[0]
    srt = tmp_path / "clip.srt"
    count = subtitles.write_srt(subtitles.clip_cues(tx.segments, clip.start, clip.end), str(srt))
    parsed = clippingpro.parse_srt(srt.read_text(encoding="utf-8-sig"))
    assert len(parsed) == count > 0
    assert all(c.start_ms < c.end_ms and c.text.strip() for c in parsed)


# Regression tests for the independent review of this bundle (agy, 2026-12-05).


def test_srt_never_prints_a_thousand_milliseconds():
    assert subtitles._fmt(1.9996) == "00:00:02,000"
    assert subtitles._fmt(3599.9999) == "01:00:00,000"
    cues = clippingpro.parse_srt("1\n00:00:00,000 --> " + subtitles._fmt(1.9996) + "\nHi.\n")
    assert cues[0].end_ms == 2000


def test_cues_are_strictly_ordered_at_millisecond_precision():
    raw = [(0.0, 1.0004, "a"), (1.0001, 1.0004, "zero length"), (0.9, 2.0, "overlaps"), (2.5, 2.4, "backwards")]
    cues = subtitles.normalize_cues(raw, 0.0, 10.0)
    assert [c[2] for c in cues] == ["a", "overlaps"]
    ms = [(round(s * 1000), round(e * 1000)) for s, e, _ in cues]
    assert all(s < e for s, e in ms)
    assert all(left[1] <= right[0] for left, right in zip(ms, ms[1:], strict=False))


def test_clip_without_words_falls_back_to_segment_captions():
    worded = Segment(0.0, 2.0, "Has words.", [Word(0.0, 1.0, " Has"), Word(1.0, 2.0, " words.")])
    bare = Segment(10.0, 14.0, "No word timings here.", [])
    cues = subtitles.clip_cues([worded, bare], 10.0, 14.0)
    assert [c[2] for c in cues] == ["No word timings here."]


def test_llm_clips_never_exceed_max_duration():
    raw = [{"start": 0, "end": 85, "title": "long"}, {"start": 100, "end": 120, "title": "ok"}]
    clips = highlights._validate_llm_clips(raw, duration=300, min_dur=10, max_dur=60, n=5)
    assert clips and all(c.end - c.start <= 60 for c in clips)


def test_source_ids_cannot_escape_the_output_folder():
    from clipsmachine import download

    assert download.safe_id("../escape") == "escape"
    assert "/" not in download.safe_id("foo/bar") and ".." not in download.safe_id("../../x")


def test_llm_endpoint_defaults_to_localhost(monkeypatch):
    monkeypatch.delenv("CLIPS_LLM_BASE_URL", raising=False)
    args = engine_cli.build_parser().parse_args(["clip.mp4"])
    assert args.llm_base_url == "http://localhost:11434/v1"


def test_playback_window_matches_the_bridge_arithmetic(monkeypatch):
    from types import SimpleNamespace

    from clipsmachine import media

    probe = {
        "format": {"start_time": "0.000000"},
        "streams": [
            {"codec_type": "video", "start_time": "0.000000", "duration": "12.800000", "avg_frame_rate": "30/1"},
            {"codec_type": "audio", "start_time": "0.023220", "duration": "12.700000", "sample_rate": "44100"},
        ],
    }
    monkeypatch.setattr(media, "_run", lambda cmd: SimpleNamespace(stdout=__import__("json").dumps(probe)))
    first, last = media.playback_window("clip.mp4")
    assert first == 0.0
    assert round(last * 1000) == 12756  # bridge: round(23.22) + 12700 + 33


# Second review round (agy re-check, 2026-12-05).


def _fake_probe(monkeypatch, probe):
    import json
    from types import SimpleNamespace

    from clipsmachine import media

    monkeypatch.setattr(media, "_run", lambda cmd: SimpleNamespace(stdout=json.dumps(probe)))
    return media


def test_playback_window_handles_silent_video(monkeypatch):
    media = _fake_probe(
        monkeypatch,
        {
            "format": {"start_time": "0"},
            "streams": [{"codec_type": "video", "start_time": "0", "duration": "10", "avg_frame_rate": "30/1"}],
        },
    )
    assert media.playback_window("x.mp4") == (0.0, 10.033)


def test_playback_window_uses_studio_frame_rate_rule(monkeypatch):
    video = {
        "codec_type": "video",
        "start_time": "0",
        "duration": "10",
        "avg_frame_rate": "30/0",
        "r_frame_rate": "60/1",
    }
    media = _fake_probe(monkeypatch, {"format": {"start_time": "0"}, "streams": [video]})
    assert media.playback_window("x.mp4") == (0.0, 10.017)  # 60 fps frame, no ZeroDivisionError


def test_unsorted_cues_are_ordered_not_dropped():
    cues = subtitles.normalize_cues([(2.0, 3.0, "b"), (0.5, 1.5, "a")], 0.0, 10.0)
    assert [c[2] for c in cues] == ["a", "b"]


def test_clip_whose_captions_fall_outside_the_encoded_file_is_not_published(monkeypatch, tmp_path):
    from clipsmachine import download, media, pipeline, transcribe

    src = tmp_path / "talk.mp4"
    src.write_bytes(b"x")
    monkeypatch.setattr(download, "resolve_source", lambda source, raw: (str(src), "talk"))
    monkeypatch.setattr(media, "probe_duration", lambda path: 30.0)
    monkeypatch.setattr(media, "extract_audio", lambda video, wav: wav)
    monkeypatch.setattr(transcribe, "transcribe", lambda wav, model_name: _transcript())
    monkeypatch.setattr(media, "cut_vertical_clip", lambda *a, **k: Path(a[3]).write_bytes(b"mp4"))
    monkeypatch.setattr(media, "playback_window", lambda path: (0.0, 0.0001))  # captions cannot fit

    opts = pipeline.Options(num_clips=2, min_duration=5, max_duration=12, output_root=str(tmp_path / "out"))
    result = pipeline.run(str(src), opts)

    assert result.clip_files == []
    out = tmp_path / "out" / "talk"
    assert not list((out / "clips").glob("*.mp4"))
    assert not list((out / "subtitles").glob("*.srt"))


def test_silent_llm_windows_fall_back_to_heuristic(monkeypatch):
    import httpx

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content": '{"clips": [{"start": 500, "end": 520, "title": "silence"}]}'}}]
            }

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Reply())
    tx = _transcript()
    tx.duration = 600.0
    clips = highlights.pick_clips(tx, 2, 5, 12, picker="llm", base_url="http://x", api_key="", model="m")
    assert clips and all(c.end <= 40 for c in clips)  # heuristic picks inside the speech


# Third review round (agy, 2026-12-05).


def test_playback_window_rounds_like_the_bridge_on_half_millisecond_ties(monkeypatch):
    video = {"codec_type": "video", "start_time": "0.0", "duration": "10.001", "avg_frame_rate": "30/1"}
    audio = {"codec_type": "audio", "start_time": "0.0005", "duration": "10.0005", "sample_rate": "44100"}
    media = _fake_probe(monkeypatch, {"format": {"start_time": "0.0"}, "streams": [video, audio]})
    first, last = media.playback_window("x.mp4")
    assert round(last * 1000) == 10033  # bridge: 0 + 10000 + 33


def test_silent_llm_windows_do_not_crowd_out_spoken_ones(monkeypatch):
    import httpx

    picks = [
        {"start": 500, "end": 510, "title": "Silent 1", "score": 0.9},
        {"start": 520, "end": 530, "title": "Silent 2", "score": 0.8},
        {"start": 0, "end": 10, "title": "Real Speech", "score": 0.7},
    ]

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": __import__("json").dumps({"clips": picks})}}]}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Reply())
    tx = _transcript()
    tx.duration = 600.0
    clips = highlights.pick_llm(tx, 2, 5, 12, base_url="http://x", api_key="", model="m")
    assert [c.title for c in clips] == ["Real Speech"]


def test_overlapping_silent_pick_does_not_evict_spoken_pick(monkeypatch):
    import json

    import httpx

    picks = [
        {"start": 5.0, "end": 20.0, "title": "Silent Tail", "score": 0.9},
        {"start": 0.0, "end": 15.0, "title": "Spoken Clip", "score": 0.7},
    ]

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": json.dumps({"clips": picks})}}]}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Reply())
    tx = Transcript([Segment(0.0, 5.0, "Important speech here.", [])], "en", duration=30.0)
    clips = highlights.pick_llm(tx, 2, 5, 20, base_url="http://x", api_key="", model="m")
    assert [c.title for c in clips] == ["Spoken Clip"]
