"""SEC-10: stock and AI media (Pexels, Pixabay, fal, Replicate) is third-party controlled, so the renderer checks
each scene visual by its magic bytes and reads it with the demuxer forced, local files only."""

import io
from pathlib import Path

import pytest
from PIL import Image

from video_studio import ingest, render
from video_studio.providers.base import ProviderError
from video_studio.timeline import Asset, AudioClip, Provenance, Timeline, VisualClip

PROV = Provenance(source="pexels", license="Pexels License")
HLS = b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"
CONCAT = b"ffconcat version 1.0\nfile '/etc/passwd'\n"


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="JPEG")
    return buf.getvalue()


def _webp() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="WEBP")
    return buf.getvalue()


MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64


def _timeline(tmp_path: Path, kind: str, body: bytes, name: str, audio: bool = False) -> Timeline:
    (tmp_path / name).write_bytes(body)
    assets = [Asset(id="v", kind=kind, path=name, sha256="0" * 64, provenance=PROV)]
    items: list = [VisualClip(asset_id="v", start_ms=0, duration_ms=1000, motion="none")]
    if audio:
        (tmp_path / "voice.wav").write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        assets.append(Asset(id="a", kind="audio", path="voice.wav", sha256="0" * 64, provenance=PROV))
        items.append(AudioClip(asset_id="a", start_ms=0, duration_ms=1000))
    return Timeline(duration_ms=1000, assets=assets, items=items)


@pytest.fixture
def ffmpeg_calls(monkeypatch):
    """Record every ffmpeg argv render() would run, without running ffmpeg."""
    calls: list[list[str]] = []
    monkeypatch.setattr(render, "_ffmpeg", lambda: "ffmpeg")

    def fake_run(cmd, timeout):
        calls.append(list(cmd))
        out = cmd[-1]
        if out != "-":
            Path(out).write_bytes(b"")

    def fake_progress(cmd, timeout, total_s, on_fraction, *, is_cancelled=None):
        calls.append(list(cmd))
        Path(cmd[-1]).write_bytes(b"")

    monkeypatch.setattr(render, "_run", fake_run)
    monkeypatch.setattr(render, "_run_with_progress", fake_progress)
    return calls


def _render(tl: Timeline, tmp_path: Path) -> None:
    render.render(tl, tmp_path, tmp_path / "work", tmp_path / "out.mp4")


def _input_options(cmd: list[str], path: str) -> list[str]:
    """The options given for the input `path`: everything between the previous input and its -i."""
    i = cmd.index(path)
    assert cmd[i - 1] == "-i"
    start = max((j + 1 for j in range(i - 1) if cmd[j] == "-i"), default=1)
    return cmd[start : i - 1]


@pytest.mark.parametrize(
    ("kind", "body", "name"),
    [
        ("video", HLS, "stock.mp4"),
        ("video", CONCAT, "stock.mp4"),
        ("video", _png(), "stock.mp4"),  # an image is not a video
        ("image", HLS, "fal_image_00.png"),
        ("image", b"GIF89a" + b"\x00" * 32, "fal_image_00.png"),
        ("image", MP4, "fal_image_00.jpg"),  # a video is not a still
        ("video", b"", "empty.mp4"),
    ],
)
def test_a_visual_that_is_not_an_allowed_format_is_refused_before_ffmpeg(tmp_path, ffmpeg_calls, kind, body, name):
    tl = _timeline(tmp_path, kind, body, name)
    with pytest.raises(ProviderError, match="scene 1") as err:
        _render(tl, tmp_path)
    assert err.value.retryable is False
    assert ffmpeg_calls == []


@pytest.mark.parametrize(
    ("kind", "body", "demuxer"),
    [
        ("video", MP4, "mov"),
        ("video", WEBM, "matroska"),
        ("image", _png(), "png_pipe"),
        ("image", _jpeg(), "jpeg_pipe"),
        ("image", _webp(), "webp_pipe"),
    ],
)
def test_a_segment_reads_its_visual_with_the_sniffed_demuxer_and_local_files_only(
    tmp_path, ffmpeg_calls, kind, body, demuxer
):
    # The file name never decides the demuxer: a JPEG saved as .png is still read as a JPEG.
    tl = _timeline(tmp_path, kind, body, "visual.png")
    _render(tl, tmp_path)
    seg = ffmpeg_calls[0]
    opts = _input_options(seg, str(tmp_path / "visual.png"))
    assert opts[opts.index("-protocol_whitelist") + 1] == "file"
    assert opts[opts.index("-f") + 1] == demuxer


def test_timeline_audio_is_read_from_local_files_only(tmp_path, ffmpeg_calls):
    tl = _timeline(tmp_path, "image", _png(), "bg.png", audio=True)
    _render(tl, tmp_path)
    final = ffmpeg_calls[-1]
    opts = _input_options(final, str(tmp_path / "voice.wav"))
    assert opts[opts.index("-protocol_whitelist") + 1] == "file"


def test_sniff_image_names_png_jpeg_and_webp_and_refuses_the_rest(tmp_path):
    for body, family in ((_png(), "png"), (_jpeg(), "jpeg"), (_webp(), "webp")):
        p = tmp_path / "x"
        p.write_bytes(body)
        assert ingest.sniff_image(p) == family
    for body in (HLS, b"GIF89a", b"RIFF\x00\x00\x00\x00WAVE", MP4, b""):
        p = tmp_path / "x"
        p.write_bytes(body)
        with pytest.raises(ingest.UploadRejected):
            ingest.sniff_image(p)


def test_one_public_cpu_limit_helper():
    assert render.cpu_limits is not None
    assert not hasattr(ingest, "_limits")
    assert not hasattr(render, "_limits")


def test_the_codec_message_names_every_codec_we_accept(tmp_path, monkeypatch):
    from video_studio import asset_library

    clip = tmp_path / "clip.mp4"
    clip.write_bytes(MP4)
    info = {
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "2.0"},
        "streams": [{"codec_type": "video", "codec_name": "gif", "width": 640, "height": 360}],
    }
    monkeypatch.setattr(ingest, "ffprobe", lambda *a, **kw: info)
    with pytest.raises(asset_library.AssetRejected) as err:
        asset_library.validate_clip(clip)
    for codec in ingest.VIDEO_CODECS:
        assert ingest.VIDEO_CODEC_LABELS[codec] in str(err.value)


def test_missing_partial_segment_raises_render_error_and_discards_stale_partial(tmp_path, monkeypatch):
    tl = _timeline(tmp_path, "image", _png(), "bg.png")
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    stale = work / "seg_000.partial.mp4"
    stale.write_bytes(b"stale-from-crashed-run")

    monkeypatch.setattr(render, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(render, "_run", lambda cmd, timeout: None)
    monkeypatch.setattr(render, "_run_with_progress", lambda *a, **kw: None)

    with pytest.raises(render.RenderError, match=r"seg_000\.partial\.mp4"):
        _render(tl, tmp_path)
    assert not stale.exists()
    assert not (work / "seg_000.mp4").exists()


def test_missing_final_partial_output_raises_render_error_and_discards_stale_partial(tmp_path, monkeypatch):
    tl = _timeline(tmp_path, "image", _png(), "bg.png")
    stale_out = tmp_path / "out.partial.mp4"
    stale_out.write_bytes(b"stale-output")

    monkeypatch.setattr(render, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(render, "_run", lambda cmd, timeout: Path(cmd[-1]).write_bytes(b"seg"))
    monkeypatch.setattr(render, "_run_with_progress", lambda *a, **kw: None)

    with pytest.raises(render.RenderError, match=r"out\.partial\.mp4"):
        _render(tl, tmp_path)
    assert not stale_out.exists()
    assert not (tmp_path / "out.mp4").exists()
