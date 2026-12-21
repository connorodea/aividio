from pathlib import Path

import pytest

from video_studio import cli, clippingpro


@pytest.fixture
def engine(monkeypatch):
    calls = []
    probe = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "20"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "duration": "20",
                "avg_frame_rate": "30/1",
            },
            {"codec_type": "audio", "codec_name": "aac", "duration": "20"},
        ],
    }

    def run(args, *, check):
        assert check
        calls.append(args)
        out = Path(args[args.index("--output") + 1]) / "episode"
        (out / "clips").mkdir(parents=True)
        (out / "subtitles").mkdir()
        (out / "clips/clip_01_Film.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom" + bytes(24))
        (out / "subtitles/clip_01_Film.srt").write_text("1\n00:00:00,200 --> 00:00:02,100\nThe bell rang.\n")
        (out / "raw").mkdir()
        (out / "raw/episode.mp4").write_bytes(b"source")

    monkeypatch.setattr(clippingpro, "_command", lambda: "/local/bin/clipsmachine")
    monkeypatch.setattr(clippingpro.subprocess, "run", run)
    monkeypatch.setattr(clippingpro.ingest, "ffprobe", lambda path, *, demuxer: probe)
    return calls, probe


def test_studio_runs_clippingpro_and_publishes_only_the_pairs(tmp_path, engine):
    calls, _ = engine
    src = tmp_path / "episode file.mp4"
    src.touch()
    out = tmp_path / "exports"
    assert cli.main(["repurpose", str(src), "--engine", "clippingpro", "--out", str(out), "--picker", "llm"]) == 0
    (args,) = calls
    assert args[-2:] == ["--", str(src)]
    assert args[args.index("--picker") + 1] == "llm"
    assert sorted(x.relative_to(out).as_posix() for x in out.rglob("*") if x.is_file()) == [
        "episode/clips/clip_01_Film.mp4",
        "episode/subtitles/clip_01_Film.srt",
    ]
    url = "https://example.org/episode.mp4?edition=1&lang=en"
    assert cli.main(["repurpose", url, "--engine", "clippingpro", "--out", str(out)]) == 1
    assert calls[1][-1] == url
    assert list(out.iterdir()) == [out / "episode"]


@pytest.mark.parametrize("option", [["--snap-scenes"], ["--min", "60"], ["--count", "0"]])
def test_engine_rejects_invalid_options_before_launch(tmp_path, engine, option):
    assert cli.main(
        ["repurpose", "https://example.org/video", "--engine", "clippingpro", "--out", str(tmp_path), *option]
    )
    assert not engine[0]


def test_invalid_render_leaves_no_partial_project(tmp_path, engine):
    engine[1]["streams"][0]["height"] = 720
    assert cli.main(["repurpose", "https://example.org/video", "--engine", "clippingpro", "--out", str(tmp_path)]) == 1
    assert not list(tmp_path.iterdir())


def test_missing_captions_do_not_publish(tmp_path, engine):
    work = tmp_path / "staged"
    movie = work / "episode/clips/cut.mp4"
    movie.parent.mkdir(parents=True)
    movie.touch()
    with pytest.raises(ValueError, match="did not return captions"):
        clippingpro._collect(work, tmp_path / "private-result", 1, 60)


@pytest.mark.parametrize(
    "stream", [{"duration": "1.021678"}, {"start_time": "3", "duration": "17"}, {"duration": "N/A"}]
)
def test_spoken_cues_need_audio_at_the_same_time(tmp_path, engine, stream):
    engine[1]["streams"][1].update(stream)
    assert cli.main(["repurpose", "https://example.org/video", "--engine", "clippingpro", "--out", str(tmp_path)]) == 1
    assert not list(tmp_path.iterdir())


def test_captions_follow_the_playback_origin_and_allow_one_encoder_frame(tmp_path, engine):
    probe = engine[1]
    probe["format"]["start_time"] = "3.0"
    probe["streams"][0]["start_time"] = "3.0"
    probe["streams"][1].update(start_time="3.212", duration="1.867", sample_rate="48000")
    # Spoken cue spans 200..2100 ms; AAC starts 12 ms later and ends 21 ms sooner.
    assert cli.main(["repurpose", "https://example.org/video", "--engine", "clippingpro", "--out", str(tmp_path)]) == 0
