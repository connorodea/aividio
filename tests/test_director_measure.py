"""Fresh director QA frames, including a real offline FFmpeg fixture."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from video_studio.director import measure


@pytest.mark.parametrize("timestamp", [-1.0, float("nan"), float("inf"), -float("inf")])
def test_invalid_timestamp_does_not_start_ffmpeg(tmp_path, monkeypatch, timestamp):
    def unexpected(*args, **kwargs):
        pytest.fail("invalid timestamp reached ffmpeg")

    monkeypatch.setattr(measure, "_stderr", unexpected)
    with pytest.raises(measure.MeasureError, match="finite and non-negative"):
        measure.sample_frames(tmp_path / "video.mp4", [timestamp], tmp_path / "qa")


@pytest.mark.parametrize("empty_file", [False, True])
def test_no_frame_cannot_reuse_old_qa_frame(tmp_path, monkeypatch, empty_file):
    out = tmp_path / "qa"
    out.mkdir()
    old = out / "frame_00.jpg"
    old.write_bytes(b"old review frame")

    def no_frame(args):
        if empty_file:
            Path(args[-1]).touch()
        return ""  # Some FFmpeg versions exit zero even if no frame is emitted.

    monkeypatch.setattr(measure, "_stderr", no_frame)
    with pytest.raises(measure.MeasureError, match="No video frame produced at 2.000 s") as exc:
        measure.sample_frames(tmp_path / "video.mp4", [2.0], out)
    assert not exc.value.retryable
    assert old.read_bytes() == b"old review frame"
    assert list(out.iterdir()) == [old]


def test_incomplete_set_does_not_replace_any_existing_frames(tmp_path, monkeypatch):
    out = tmp_path / "qa"
    out.mkdir()
    old = out / "frame_00.jpg"
    old.write_bytes(b"old first frame")

    def first_only(args):
        dest = Path(args[-1])
        if dest.name == "frame_00.jpg":
            dest.write_bytes(b"new first frame")
        return ""

    monkeypatch.setattr(measure, "_stderr", first_only)
    with pytest.raises(measure.MeasureError, match="No video frame produced at 2.000 s"):
        measure.sample_frames(tmp_path / "video.mp4", [0.1, 2.0], out)
    assert old.read_bytes() == b"old first frame"
    assert list(out.iterdir()) == [old]


@pytest.mark.render
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_fresh_frames_from_real_video_replace_prior_attempt(tmp_path):
    video = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=108x192:rate=10",
            "-t",
            "1",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    out = tmp_path / "qa"
    out.mkdir()
    old = out / "frame_00.jpg"
    old.write_bytes(b"stale")
    frames = measure.sample_frames(video, [0.1, 0.6], out)
    assert frames == [old, out / "frame_01.jpg"]
    assert frames[0].read_bytes() != frames[1].read_bytes()
    for frame in frames:
        with Image.open(frame) as image:
            assert image.size == (360, 640)
            image.verify()
    assert not list(out.glob(".sample-*"))


@pytest.mark.parametrize(
    "audio",
    [
        {"codec_type": "audio", "start_time": "0.0"},
        {"codec_type": "audio", "start_time": "N/A", "duration": "3.0"},
        {"codec_type": "audio", "start_time": "0.0", "duration": "nan"},
        {"codec_type": "audio", "start_time": "0.0", "duration": "0"},
        None,
    ],
)
def test_missing_or_invalid_stream_timing_is_not_accepted(monkeypatch, tmp_path, audio):
    streams = [{"codec_type": "video", "start_time": "0.0", "duration": "3.0"}]
    if audio is not None:
        streams.append(audio)
    monkeypatch.setattr(measure.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(
        measure,
        "_run",
        lambda *args: subprocess.CompletedProcess([], 0, stdout=json.dumps({"streams": streams}).encode()),
    )
    with pytest.raises(measure.MeasureError, match="Cannot verify audio/video stream timing"):
        measure.stream_spans(tmp_path / "fixture.mp4")


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [(0.02, 3.02, None), (0.5, 3.0, "start mismatch"), (0.0, 1.0, "end mismatch"), (0.0, 4.0, "end mismatch")],
)
def test_stream_alignment_problems(start, end, expected):
    report = measure.MediaReport(
        duration_s=3,
        loudness_lufs=-16,
        video_span=measure.Stretch(0, 3),
        audio_span=measure.Stretch(start, end),
    )
    problems = report.problems()
    if expected is None:
        assert problems == []
    else:
        assert len(problems) == 1 and expected in problems[0]


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
@pytest.mark.parametrize("audio_seconds", [1, 3])
def test_real_mp4_detects_truncated_audio_despite_valid_container_duration(tmp_path, audio_seconds):
    video = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x288:rate=30:duration=3",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={audio_seconds}",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    report = measure.measure(video)
    assert report.duration_s == pytest.approx(3, abs=0.05)
    assert report.video_span is not None and report.audio_span is not None
    assert report.video_span.seconds == pytest.approx(3, abs=0.05)
    assert report.audio_span.seconds == pytest.approx(audio_seconds, abs=0.05)
    assert -26 <= report.loudness_lufs <= -14
    assert report.black == report.frozen == []
    if audio_seconds == 1:
        assert any("stream end mismatch" in p for p in report.problems())
    else:
        assert report.problems() == []


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
def test_real_mp4_rejects_decoder_errors_even_with_valid_metadata(tmp_path):
    video = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x288:rate=30:duration=3",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=3",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    assert measure.measure(video).problems() == []
    spans = measure.stream_spans(video)
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_entries",
            "packet=pos,size",
            "-of",
            "json",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    packets = json.loads(probe.stdout)["packets"]
    packet = packets[len(packets) // 2]
    pos, size = int(packet["pos"]), int(packet["size"])
    data = bytearray(video.read_bytes())
    assert 0 < pos < pos + size <= len(data)
    # Break a length-prefixed H.264 packet, leaving the MP4 index and stream durations intact.
    data[pos : pos + size] = b"\xff" * size
    video.write_bytes(data)
    assert measure.stream_spans(video) == spans
    with pytest.raises(measure.MeasureError) as exc:
        measure.measure(video)
    assert not exc.value.retryable


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
@pytest.mark.parametrize(("black_frames", "tail"), [(15, True), (16, True), (15, False), (16, False)])
def test_blackout_duration_includes_the_last_displayed_frame(tmp_path, black_frames, tail):
    video = tmp_path / "blackout.mp4"
    sources = [
        "testsrc2=size=160x288:rate=30:duration=2",
        f"color=c=black:size=160x288:rate=30:duration={black_frames / 30}",
    ]
    if not tail:
        sources.append("testsrc2=size=160x288:rate=30:duration=1")
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for source in sources:
        cmd += ["-f", "lavfi", "-i", source]
    duration = 2 + black_frames / 30 + (0 if tail else 1)
    cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"]
    cmd += [
        "-filter_complex",
        "".join(f"[{i}:v]" for i in range(len(sources))) + f"concat=n={len(sources)}:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        f"{len(sources)}:a",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(video),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    report = measure.measure(video)
    assert report.duration_s == pytest.approx(duration, abs=0.002)
    assert len(report.black) == 1
    assert report.black[0].start_s == pytest.approx(2)
    assert report.black[0].seconds == pytest.approx(black_frames / 30, abs=0.001)
    assert bool(report.problems()) == (black_frames > 15)


def test_terminal_blackout_excludes_audio_only_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "_stderr", lambda args: "lavfi.black_start=2\nblack_start:2 black_end:2.5")
    monkeypatch.setattr(measure.shutil, "which", lambda _: "ffprobe")

    def probe(cmd, timeout):
        assert "v:0" in cmd and "stream=duration" in cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=b"2.533333\n")

    monkeypatch.setattr(measure, "_run", probe)
    assert measure.black_stretches(tmp_path / "video.mp4") == [measure.Stretch(2, 2.533333)]


@pytest.mark.parametrize("duration", [b"N/A", b"nan", b"inf", b"0", b"1.9"])
def test_unverifiable_terminal_blackout_fails_closed(tmp_path, monkeypatch, duration):
    monkeypatch.setattr(measure, "_stderr", lambda args: "lavfi.black_start=2\nblack_start:2 black_end:2.5")
    monkeypatch.setattr(measure.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(measure, "_run", lambda *args: subprocess.CompletedProcess([], 0, stdout=duration))
    with pytest.raises(measure.MeasureError, match="Cannot verify terminal black stretch"):
        measure.black_stretches(tmp_path / "video.mp4")


def test_short_closed_blackout_does_not_trigger_eof_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "_stderr", lambda args: "lavfi.black_start=1\nlavfi.black_end=1.033333")

    def unexpected(*args):
        pytest.fail("closed blackout reached ffprobe")

    monkeypatch.setattr(measure, "_run", unexpected)
    assert measure.black_stretches(tmp_path / "video.mp4") == []


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
@pytest.mark.parametrize(("frozen_frames", "tail"), [(74, True), (75, True), (76, True), (74, False)])
def test_frozen_span_excludes_encoder_audio_tail(tmp_path, frozen_frames, tail):
    video = tmp_path / "freeze.mp4"
    sources = [
        "testsrc2=size=160x288:rate=30:duration=1",
        f"color=c=red:size=160x288:rate=30:duration={frozen_frames / 30}",
    ]
    if not tail:
        sources.append("testsrc2=size=160x288:rate=30:duration=1")
    duration = 1 + frozen_frames / 30 + (0 if tail else 1)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
    for source in sources:
        cmd += ["-f", "lavfi", "-i", source]
    cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration + 0.1}"]
    cmd += [
        "-filter_complex",
        "".join(f"[{i}:v]" for i in range(len(sources))) + f"concat=n={len(sources)}:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        f"{len(sources)}:a",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(video),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    assert measure.media_duration_s(video) == pytest.approx(duration + 0.1, abs=0.002)
    spans = measure.frozen_stretches(video)
    assert len(spans) == 1
    assert spans[0].start_s == pytest.approx(1)
    assert spans[0].seconds == pytest.approx(frozen_frames / 30, abs=0.001)
    assert (spans[0].seconds > 2.5) == (frozen_frames > 75)


@pytest.mark.parametrize("duration", [b"N/A", b"nan", b"inf", b"0", b"0.5"])
def test_unverifiable_terminal_freeze_fails_closed(tmp_path, monkeypatch, duration):
    monkeypatch.setattr(measure, "_stderr", lambda args: "lavfi.freezedetect.freeze_start: 1")
    monkeypatch.setattr(measure.shutil, "which", lambda _: "ffprobe")
    monkeypatch.setattr(measure, "_run", lambda *args: subprocess.CompletedProcess([], 0, stdout=duration))
    with pytest.raises(measure.MeasureError, match="Cannot verify terminal frozen stretch"):
        measure.frozen_stretches(tmp_path / "fixture.mp4")


@pytest.mark.parametrize(
    "events",
    [
        "freeze_start: nan",
        "freeze_start: -1",
        "freeze_end: 2",
        "freeze_start: 2\nfreeze_end: 1",
        "freeze_start: 1\nfreeze_start: 2",
    ],
)
def test_invalid_freeze_transition_fails_closed(tmp_path, monkeypatch, events):
    monkeypatch.setattr(measure, "_stderr", lambda args: events)
    with pytest.raises(measure.MeasureError, match="Invalid freeze transition"):
        measure.frozen_stretches(tmp_path / "fixture.mp4")


def test_closed_freeze_does_not_probe_container_duration(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "_stderr", lambda args: "freeze_start: 1\nfreeze_end: 3")

    def unexpected(*args):
        pytest.fail("closed freeze reached ffprobe")

    monkeypatch.setattr(measure, "_run", unexpected)
    assert measure.frozen_stretches(tmp_path / "fixture.mp4") == [measure.Stretch(1, 3)]


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        ("silence_start: 1\nsilence_end: 4", [measure.Stretch(1.25, 4.25)]),
        ("silence_start: 3", [measure.Stretch(3.25, 6.25)]),
        ("", []),
    ],
)
def test_silence_transitions_use_output_time(monkeypatch, tmp_path, events, expected):
    monkeypatch.setattr(measure, "_stderr", lambda args: events)
    assert measure.silent_stretches(tmp_path / "fixture.mp4", measure.Stretch(0.25, 6.25)) == expected


@pytest.mark.parametrize("events", ["silence_end: 3", "silence_start: nan", "silence_start: 2\nsilence_end: 1"])
def test_invalid_silence_transitions_fail_closed(monkeypatch, tmp_path, events):
    monkeypatch.setattr(measure, "_stderr", lambda args: events)
    with pytest.raises(measure.MeasureError, match="Invalid silence transition"):
        measure.silent_stretches(tmp_path / "fixture.mp4", measure.Stretch(0, 6))


@pytest.mark.parametrize(
    ("narration", "expected"),
    [
        (measure.Stretch(0, 6), True),
        (measure.Stretch(0, 3), False),
        (measure.Stretch(0, 4), False),
        (measure.Stretch(0, 5), True),
    ],
)
def test_silence_only_counts_during_narration(narration, expected):
    report = measure.MediaReport(duration_s=6, loudness_lufs=-20, silent=[measure.Stretch(3, 6)])
    assert report.problems() == []
    problems = report.to_dict(narration_spans=[narration])["problems"]
    assert bool(problems) == expected
    if expected:
        assert "silent mix during narration" in problems[0]


@pytest.mark.render
@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs ffmpeg and ffprobe")
@pytest.mark.parametrize(
    ("mute", "narration_end", "expected"),
    [("0", 6, False), ("between(t,1,4.5)", 6, True), ("gte(t,3)", 3, False)],
)
def test_real_media_silence_inside_narration_not_intentional_tail(tmp_path, mute, narration_end, expected):
    video = tmp_path / "fixture.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=30:duration=6",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=6",
            "-af",
            f"volume=0:enable='{mute}'",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    report = measure.measure(video)
    assert report.problems() == []  # Duration, integrated loudness, and picture alone cannot identify the gap.
    assert bool(report.to_dict(narration_spans=[measure.Stretch(0, narration_end)])["problems"]) == expected
