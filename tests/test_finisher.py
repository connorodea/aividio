"""The finish step for a studio render: DaVinci Resolve when it is available, the ffmpeg video otherwise.

Nothing here starts Resolve. ``finish_with_resolve`` is replaced with a fake, because this Mac has Resolve installed
and a test must never launch it.
"""

import pytest

from video_studio import finisher
from video_studio.config import Settings
from video_studio.resolve_finish import Preset, ResolveUnavailableError


def _settings(enabled: bool) -> Settings:
    return Settings(vs_resolve=enabled)  # the field's alias is the env name, so the keyword is vs_resolve


@pytest.fixture
def job(tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    timeline = job_dir / "edit.fcpxml"
    timeline.write_text("<fcpxml/>", encoding="utf-8")
    out = job_dir / "output.mp4"
    out.write_bytes(b"ffmpeg video")
    return job_dir, timeline, out


def test_resolve_is_off_by_default_and_turned_on_by_vs_resolve(monkeypatch):
    monkeypatch.delenv("VS_RESOLVE", raising=False)
    assert Settings().resolve_enabled is None
    monkeypatch.setenv("VS_RESOLVE", "true")
    assert Settings().resolve_enabled is True


def test_resolve_off_keeps_the_ffmpeg_video_and_never_calls_resolve(job, monkeypatch):
    job_dir, timeline, out = job

    def must_not_run(*args, **kwargs):
        raise AssertionError("Resolve must not be called when VS_RESOLVE is off")

    monkeypatch.setattr(finisher, "finish_with_resolve", must_not_run)
    result = finisher.finish_render(_settings(False), job_dir, timeline, out)
    assert result["finisher"] == "ffmpeg"
    assert out.read_bytes() == b"ffmpeg video"


def test_resolve_unavailable_keeps_the_ffmpeg_video_and_says_ffmpeg(job, monkeypatch):
    job_dir, timeline, out = job

    def unavailable(job_dir, timeline_file, out_path, **kwargs):
        raise ResolveUnavailableError("DaVinci Resolve Studio executable was not found")

    monkeypatch.setattr(finisher, "finish_with_resolve", unavailable)
    result = finisher.finish_render(_settings(True), job_dir, timeline, out)
    assert result["finisher"] == "ffmpeg"
    assert "not available" in result["finisher_reason"]
    assert out.read_bytes() == b"ffmpeg video"
    assert not list(job_dir.glob("*.resolve.mp4"))


def test_resolve_failure_of_any_kind_falls_back_to_ffmpeg(job, monkeypatch):
    job_dir, timeline, out = job

    def broken(job_dir, timeline_file, out_path, **kwargs):
        raise ValueError("media is outside the job directory")

    monkeypatch.setattr(finisher, "finish_with_resolve", broken)
    result = finisher.finish_render(_settings(True), job_dir, timeline, out)
    assert result["finisher"] == "ffmpeg"
    assert "could not finish the video" in result["finisher_reason"]
    assert "the ffmpeg video is kept" in result["finisher_reason"]
    assert "ValueError" not in result["finisher_reason"]  # no Python class names in what the user reads
    assert out.read_bytes() == b"ffmpeg video"


def test_resolve_available_replaces_the_video_with_the_resolve_render(job, monkeypatch):
    job_dir, timeline, out = job
    calls = []

    def fake_resolve(job_dir, timeline_file, out_path, **kwargs):
        calls.append((job_dir, timeline_file, out_path))
        out_path.write_bytes(b"resolve video")
        return object()

    monkeypatch.setattr(finisher, "finish_with_resolve", fake_resolve)
    result = finisher.finish_render(_settings(True), job_dir, timeline, out)
    assert result == {"finisher": "resolve", "finisher_reason": None}
    assert out.read_bytes() == b"resolve video"
    assert len(calls) == 1 and calls[0][1] == timeline
    assert calls[0][2] != out and calls[0][2].suffix == ".mp4"
    assert not calls[0][2].exists()


def test_resolve_output_that_fails_the_check_never_replaces_the_ffmpeg_video(job, monkeypatch):
    job_dir, timeline, out = job

    def fake_resolve(job_dir, timeline_file, out_path, **kwargs):
        out_path.write_bytes(b"wrong length")
        return object()

    def check(path):
        raise RuntimeError("length 9000 ms, wanted 4000 ms")

    monkeypatch.setattr(finisher, "finish_with_resolve", fake_resolve)
    result = finisher.finish_render(_settings(True), job_dir, timeline, out, check=check)
    assert result["finisher"] == "ffmpeg"
    assert "did not match the cut" in result["finisher_reason"]
    assert "RuntimeError" not in result["finisher_reason"]
    assert out.read_bytes() == b"ffmpeg video"
    assert not list(job_dir.glob("*.resolve.mp4"))


def test_resolve_renders_at_the_size_of_the_ffmpeg_video(job, monkeypatch):
    job_dir, timeline, out = job
    seen = {}

    def fake_resolve(job_dir, timeline_file, out_path, **kwargs):
        seen.update(kwargs)
        out_path.write_bytes(b"resolve video")
        return object()

    monkeypatch.setattr(finisher, "finish_with_resolve", fake_resolve)
    wide = Preset(width=640, height=360, format="mp4", codec="H264")
    finisher.finish_render(_settings(True), job_dir, timeline, out, preset=wide)
    assert seen["preset"] == wide


def test_check_facts_are_reported_when_resolve_wins(job, monkeypatch):
    job_dir, timeline, out = job

    def fake_resolve(job_dir, timeline_file, out_path, **kwargs):
        out_path.write_bytes(b"resolve video")
        return object()

    monkeypatch.setattr(finisher, "finish_with_resolve", fake_resolve)
    result = finisher.finish_render(
        _settings(True), job_dir, timeline, out, check=lambda p: {"duration_ms": 4000, "size_bytes": 13}
    )
    assert result == {"finisher": "resolve", "finisher_reason": None, "duration_ms": 4000, "size_bytes": 13}


@pytest.mark.parametrize("duration_ms", [1000, 60_000, 180_000])
def test_master_keeps_shorts_including_boundary(tmp_path, duration_ms):
    assert finisher.finish_master(Settings(), tmp_path / "absent.mp4", duration_ms)["finisher"] == "ffmpeg"


def test_full_length_timeout_scales_without_overriding_a_site_limit(monkeypatch):
    monkeypatch.delenv("VS_RENDER_TIMEOUT_S", raising=False)
    assert finisher._master_timeout(Settings(), 840_000) == 10_560
    assert finisher._master_timeout(Settings(), 1000) == 900
    monkeypatch.setenv("VS_RENDER_TIMEOUT_S", "777")
    assert finisher._master_timeout(Settings(), 840_000) == 777


def test_disabled_full_length_never_opens_media(tmp_path):
    assert "turned off" in finisher.finish_master(_settings(False), tmp_path / "absent.mp4", 840_000)["finisher_reason"]


@pytest.mark.parametrize("defect", [None, "truncate", "corrupt", "format"])
def test_composed_master_preserves_tracks_and_checks_frame_count(tmp_path, monkeypatch, defect):
    import subprocess
    from pathlib import Path

    from video_studio import resolve_finish
    from video_studio.render import _ffmpeg, probe

    monkeypatch.delenv("VS_RESOLVE", raising=False)
    # Force the private route on a small real media fixture, even on Linux builders.
    for name in ("RESOLVE_EXECUTABLE", "RESOLVE_PYTHON"):
        monkeypatch.setattr(resolve_finish, name, Path(__file__))
    monkeypatch.setattr(finisher, "FULL_LENGTH_MS", 0)
    out = tmp_path / "output.mp4"
    captions = tmp_path / "test.srt"
    captions.write_text("1\n00:00:00,000 --> 00:00:01,000\nA second look\n")
    subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=48x80:r=24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=d=1",
            "-i",
            str(captions),
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-c:s",
            "mov_text",
            str(out),
        ],
        check=True,
    )
    original = out.read_bytes()
    calls = []

    def native(job, xml, staged, preset, **kwargs):
        assets = resolve_finish.media_paths_from_fcpxml(xml.read_text(), job)
        assert assets == [str(job / "master.mp4")]
        assert kwargs["private"] is True and preset.fps == 24
        # Model a native client that discards audio and captions or silently shortens the picture.
        limit = ["-frames:v", "12"] if defect == "truncate" else []
        subprocess.run(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-i",
                str(job / "master.mp4"),
                "-map",
                "0:v:0",
                *limit,
                *(["-c:v", "libx264", "-pix_fmt", "yuv444p"] if defect == "format" else ["-c", "copy"]),
                str(staged),
            ],
            check=True,
        )
        if defect == "corrupt":
            import json

            packets = json.loads(
                subprocess.check_output(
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
                        str(staged),
                    ]
                )
            )["packets"]
            packet = packets[-2]
            with staged.open("r+b") as handle:
                handle.seek(int(packet["pos"]))
                handle.write(bytes(int(packet["size"])))
        calls.append(True)
        return resolve_finish.FinishResult(staged, "vs-test-01234567", ())

    monkeypatch.setattr(finisher, "finish_with_resolve", native)
    result = finisher.finish_master(Settings(), out, 1000)
    if defect:
        assert result["finisher"] == "ffmpeg"
        assert out.read_bytes() == original
        assert not out.with_suffix(".finisher.json").exists()
        return
    assert result["finisher"] == "resolve"
    assert finisher.finish_master(Settings(), out, 1000) == result
    assert len(calls) == 1
    streams = probe(out)["streams"]
    assert [(v["codec_type"], v["codec_name"]) for v in streams] == [
        ("video", "h264"),
        ("audio", "aac"),
        ("subtitle", "mov_text"),
    ]
    assert streams[0]["width"] == 48 and streams[0]["height"] == 80


def test_private_finish_refuses_an_existing_library_before_mutation():
    from video_studio.resolve_finish import ResolveFinishError, _private_resolve

    class Bridge:
        def scriptapp(self, name):
            return self

        def GetProjectManager(self):
            return self

        def GetCurrentDatabase(self):
            return {"DbName": "My library", "DbType": "Disk"}

        def GetDatabaseList(self):
            return [self.GetCurrentDatabase()]

    with pytest.raises(ResolveFinishError, match="private Resolve project library"):
        _private_resolve(Bridge(), "Studio123")


def test_buffered_master_mux_keeps_original_payloads_and_streaming_header(tmp_path):
    import hashlib
    import subprocess

    import pytest

    av = pytest.importorskip("av")
    from video_studio.master_mux import copy_tracks
    from video_studio.render import _ffmpeg

    approved, native, final = (tmp_path / name for name in ("approved.mp4", "native.mp4", "final.mp4"))
    srt = tmp_path / "captions.srt"
    srt.write_text("1\n00:00:00,100 --> 00:00:00,800\nThe rain has stopped.\n")
    subprocess.run(
        [
            _ffmpeg(),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=80x48:r=24:d=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=321:duration=1",
            "-i",
            str(srt),
            "-map",
            "0:v",
            "-map",
            "1:a",
            "-map",
            "2:s",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-c:s",
            "mov_text",
            "-metadata:s:s:0",
            "language=eng",
            "-disposition:s:0",
            "default",
            str(approved),
        ],
        check=True,
    )
    subprocess.run(
        [_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "color=cyan:s=80x48:r=24:d=1", "-c:v", "libx264", str(native)],
        check=True,
    )
    copy_tracks(native, approved, final)

    def payloads(path):
        with av.open(str(path)) as media:
            records = {
                s.index: (s.type, s.metadata.get("language"), int(s.disposition), hashlib.sha256())
                for s in media.streams
            }
            for packet in media.demux():
                if packet.dts is not None:
                    records[packet.stream.index][-1].update(packet)
            return {kind: (lang, flags, digest.hexdigest()) for kind, lang, flags, digest in records.values()}

    result, source = payloads(final), payloads(approved)
    assert result["video"] == payloads(native)["video"]
    assert result["audio"] == source["audio"] and result["subtitle"] == source["subtitle"]
    data = final.read_bytes()
    assert 0 < data.index(b"moov") < data.index(b"mdat")
