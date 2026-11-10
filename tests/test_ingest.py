import uuid

import pytest

from tests.upload_fixtures import (
    make_mislabelled_mkv,
    make_short_audio_video,
    make_silent_video,
    make_video,
    needs_ffmpeg,
)
from video_studio import ingest
from video_studio.ingest import UploadRejected, validate_probe


def probe(fmt="mov,mp4,m4a,3gp,3g2,mj2", duration="10.0", vcodec="h264", w=1920, h=1080, audio=True, **vextra):
    streams = [{"codec_type": "video", "codec_name": vcodec, "width": w, "height": h, "avg_frame_rate": "30000/1001"}]
    streams[0].update(vextra)
    if audio:
        streams.append({"codec_type": "audio", "codec_name": "aac"})
    return {"format": {"format_name": fmt, "duration": duration}, "streams": streams}


def test_paths_are_built_from_uuids_only(tmp_path):
    t, u = uuid.uuid4(), uuid.uuid4()
    assert ingest.source_path(tmp_path, t, u) == tmp_path / "tenants" / str(t) / "uploads" / str(u) / "source"
    assert ingest.part_path(tmp_path, t, u).name == "source.part"


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("../../etc/passwd.mp4", "passwd.mp4"),
        ("C:\\Users\\me\\talk.mov", "talk.mov"),
        ("evil\x00name\r\n.mp4", "evilname.mp4"),
        ("", "video"),
        ("a" * 300 + ".mp4", "a" * 200),
    ],
)
def test_clean_filename(raw, clean):
    assert ingest.clean_filename(raw) == clean


def test_check_extension():
    ingest.check_extension("Talk.MP4")
    for bad in ("notes.txt", "clip", "x.mp4.exe", "x.gif"):
        with pytest.raises(UploadRejected):
            ingest.check_extension(bad)


def test_append_chunk_writes_at_offset_and_truncates(tmp_path):
    p = tmp_path / "a" / "source.part"
    assert ingest.append_chunk(p, 0, b"hello") == 5
    assert ingest.append_chunk(p, 5, b" world") == 11
    assert ingest.append_chunk(p, 5, b"!") == 6  # a retried chunk overwrites the tail
    assert p.read_bytes() == b"hello!"


def test_sniff(tmp_path):
    mp4, mkv, txt = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00")
    mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 12)
    txt.write_bytes(b"#EXTM3U\nhttp://169.254.169.254/\n")
    assert ingest.sniff(mp4) == "isobmff" and ingest.sniff(mkv) == "matroska"
    with pytest.raises(UploadRejected):
        ingest.sniff(txt)


def test_validate_probe_accepts_a_normal_video():
    media = validate_probe(probe(), 60, "isobmff")
    assert (media.container, media.duration_ms, media.width, media.height) == ("mov", 10_000, 1920, 1080)
    assert media.fps == pytest.approx(29.97)


def test_validate_probe_swaps_dimensions_for_rotated_phone_video():
    media = validate_probe(probe(w=1920, h=1080, side_data_list=[{"rotation": -90}]), 60, "isobmff")
    assert (media.width, media.height, media.rotation) == (1080, 1920, 270)


@pytest.mark.parametrize(
    ("info", "family", "message"),
    [
        (probe(fmt="hls"), "isobmff", "unsupported container"),
        (probe(fmt="matroska,webm"), "isobmff", "do not match"),
        (probe(vcodec="gif"), "isobmff", "unsupported video codec"),
        (probe(audio=False), "isobmff", "no audio track"),
        (probe(w=8000), "isobmff", "outside"),
        (probe(duration="0.4"), "isobmff", "shorter than one second"),
        (probe(duration="61"), "isobmff", "allows up to 60 s"),
        (probe(duration="nan-ish"), "isobmff", "no readable duration"),
        ({"format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "5"}, "streams": []}, "isobmff", "no video"),
    ],
)
def test_validate_probe_rejections(info, family, message):
    with pytest.raises(UploadRejected, match=message):
        validate_probe(info, 60, family)


def test_audio_shorter_than_the_video_is_accepted():
    info = probe(duration="11.433")
    info["streams"][0]["duration"] = "11.433"
    info["streams"][1]["duration"] = "9.509"
    assert validate_probe(info, 60, "isobmff").duration_ms == 11_433


@pytest.mark.parametrize(
    "vextra",
    [{"duration": "4.0"}, {"tags": {"DURATION": "00:00:04.000000000"}}, {"tags": {"duration": "00:00:04.0"}}],
)
def test_video_track_shorter_than_the_stated_length_is_rejected(vextra):
    fmt = "matroska,webm" if "tags" in vextra else "mov,mp4,m4a,3gp,3g2,mj2"
    info = probe(fmt=fmt, duration="30")
    info["streams"][0].update(vextra)
    with pytest.raises(UploadRejected, match="says it is 30.0 s long but its video track lasts 4.0 s"):
        validate_probe(info, 60, "matroska" if "tags" in vextra else "isobmff")


@pytest.mark.parametrize(("value", "ms"), [("10.5", 10_500), ("N/A", None), (None, None)])
def test_stream_duration_reads_duration_or_matroska_tag(value, ms):
    assert ingest.stream_duration_ms({"duration": value}) == ms
    assert ingest.stream_duration_ms({"tags": {"DURATION": "01:02:03.500000000"}}) == 3_723_500
    assert ingest.stream_duration_ms({"tags": {"DURATION": "garbage"}}) is None


def test_cover_art_is_not_a_video_track():
    info = probe()
    info["streams"][0]["disposition"] = {"attached_pic": 1}
    with pytest.raises(UploadRejected, match="no video"):
        validate_probe(info, 60, "isobmff")


@needs_ffmpeg
def test_finalize_accepts_real_mp4_and_webm(tmp_path):
    for container in ("mp4", "webm"):
        part = make_video(tmp_path / f"in.{container}", 2.0, "320x240", container)
        dest = tmp_path / f"source-{container}"
        media, sha = ingest.finalize(part, dest, 60)
        assert dest.exists() and not part.exists() and len(sha) == 64
        assert media.container == ("mov" if container == "mp4" else "matroska")
        assert 1900 <= media.duration_ms <= 2100 and (media.width, media.height) == (320, 240)


@needs_ffmpeg
def test_finalize_rejects_and_deletes(tmp_path):
    silent = make_silent_video(tmp_path / "silent.mp4")
    with pytest.raises(UploadRejected, match="no audio"):
        ingest.finalize(silent, tmp_path / "s1", 60)
    assert not silent.exists()
    long = make_video(tmp_path / "long.mp4", 3.0, "160x120")
    with pytest.raises(UploadRejected, match="allows up to 2 s"):
        ingest.finalize(long, tmp_path / "s2", 2)
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
    with pytest.raises(UploadRejected, match="could not be read"):
        ingest.finalize(junk, tmp_path / "s3", 60)
    assert not junk.exists()
    lying = make_mislabelled_mkv(tmp_path / "lying.mkv", real_s=4, claimed_s=30)
    with pytest.raises(UploadRejected, match="video track lasts 4.0 s"):
        ingest.finalize(lying, tmp_path / "s4", 60)
    assert not lying.exists()


@needs_ffmpeg
def test_finalize_accepts_an_mp4_whose_audio_ends_early(tmp_path):
    part = make_short_audio_video(tmp_path / "talk.mp4", video_s=11.4, audio_s=9.5, size="320x240")
    media, _ = ingest.finalize(part, tmp_path / "source", 60)
    assert abs(media.duration_ms - 11_400) <= 100


@needs_ffmpeg
def test_ffprobe_refuses_network_protocols(tmp_path):
    # A playlist pointing at a URL must not make ffprobe fetch anything.
    playlist = tmp_path / "x.m3u8"
    playlist.write_text("#EXTM3U\n#EXTINF:1,\nhttp://127.0.0.1:9/evil.ts\n")
    with pytest.raises(UploadRejected):
        ingest.ffprobe(playlist, timeout=10)


def test_delete_upload_files(tmp_path):
    from types import SimpleNamespace

    t, u = uuid.uuid4(), uuid.uuid4()
    p = ingest.source_path(tmp_path, t, u)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"x")
    ingest.delete_upload_files(SimpleNamespace(data_dir=tmp_path, storage_backend="local"), t, u)
    assert not p.parent.exists()


@pytest.mark.parametrize(
    ("magic", "demuxer"), [(b"\x00\x00\x00\x18ftypisom", "mov"), (b"\x1a\x45\xdf\xa3", "matroska")]
)
def test_finalize_forces_the_sniffed_demuxer_on_ffprobe(tmp_path, monkeypatch, magic, demuxer):
    """ffprobe must not pick its own demuxer from the content: it reads the file as the family the magic bytes say."""
    import json
    import subprocess

    cmds = []

    def fake_run(cmd, **_kw):
        cmds.append(cmd)
        fmt = "mov,mp4,m4a,3gp,3g2,mj2" if demuxer == "mov" else "matroska,webm"
        return subprocess.CompletedProcess(cmd, 0, json.dumps(probe(fmt=fmt)).encode(), b"")

    monkeypatch.setattr(ingest.subprocess, "run", fake_run)
    monkeypatch.setattr(ingest.shutil, "which", lambda _name: "/usr/bin/ffprobe")
    part = tmp_path / "source.part"
    part.write_bytes(magic + b"\x00" * 64)
    ingest.finalize(part, tmp_path / "source", 60)
    (cmd,) = cmds
    assert cmd[cmd.index("-f") + 1] == demuxer and cmd.index("-f") < cmd.index(str(part))


def test_unsupported_extension_is_not_echoed():
    with pytest.raises(UploadRejected) as exc:
        ingest.check_extension("clip.SEC9-MARKER-do-not-echo-7f3a")
    assert "sec9-marker" not in str(exc.value).lower()  # the suffix is lower-cased before it is echoed
