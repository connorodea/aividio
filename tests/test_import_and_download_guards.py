"""Regression tests for Findings #13 (file import controls) and #14 (bounded HTTPS downloader & image verification)."""

from __future__ import annotations

import io
import math
import struct
import uuid
import wave
from pathlib import Path

import httpx
import pytest
from PIL import Image

from video_studio.audio_analysis import detect_silence_gaps
from video_studio.presenter_portraits import PresenterPortraitError, PresenterPortraitStore
from video_studio.providers import netguard
from video_studio.providers.base import ProviderError
from video_studio.providers.pixabay import PixabayImageProvider
from video_studio.rms_mix import RmsMixError, mix_voice_and_music_rms


def _make_png(path: Path, size: tuple[int, int] = (32, 32)) -> Path:
    img = Image.new("RGB", size, (40, 120, 200))
    img.save(path, format="PNG")
    return path


def _make_png_bytes(size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (10, 90, 180)).save(buf, format="PNG")
    return buf.getvalue()


def _make_wav(path: Path, *, duration_s: float = 1.2, freq: float = 440.0, rate: int = 24000) -> Path:
    n = int(rate * duration_s)
    samples = [int(10000 * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(n)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(struct.pack(f"<{n}h", *samples))
    return path


def _fake_dns(host: str, port: int, **_: object):
    if host in ("127.0.0.1", "localhost", "internal.local", "169.254.169.254"):
        return [(2, 1, 6, "", ("127.0.0.1", port))]
    return [(2, 1, 6, "", ("93.184.216.34", port))]


# ---------------------------------------------------------------------------
# Finding #14: Per-hop redirect SSRF protection & image decode verification
# ---------------------------------------------------------------------------


def test_pixabay_image_rejects_redirect_to_private_host_and_invalid_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr(netguard, "_resolve", _fake_dns)
    seen_hosts: list[str] = []

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host or "")
        if request.url.host == "pixabay.com":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "id": 7,
                            "pageURL": "https://pixabay.com/photos/7/",
                            "user": "alice",
                            "largeImageURL": "https://cdn.pixabay.com/photo/7.jpg",
                            "imageWidth": 1080,
                            "imageHeight": 1920,
                        }
                    ]
                },
            )
        if request.headers["host"] == "cdn.pixabay.com":
            assert request.url.host == "93.184.216.34"
            assert request.extensions["sni_hostname"] == "cdn.pixabay.com"
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})
        raise AssertionError(f"must never follow redirect to {request.url}")

    with httpx.Client(transport=httpx.MockTransport(redirect_handler), follow_redirects=True) as http:
        prov = PixabayImageProvider("pix-key", client=http)
        with pytest.raises(ProviderError, match="non-https"):
            prov.fetch("ocean", 0, tmp_path, 1080, 1920)
    assert "169.254.169.254" not in seen_hosts

    def garbage_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pixabay.com":
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "id": 8,
                            "pageURL": "https://pixabay.com/photos/8/",
                            "user": "bob",
                            "largeImageURL": "https://cdn.pixabay.com/photo/8.jpg",
                            "imageWidth": 1080,
                            "imageHeight": 1920,
                        }
                    ]
                },
            )
        return httpx.Response(200, content=b"<html>not an image</html>")

    with httpx.Client(transport=httpx.MockTransport(garbage_handler)) as http:
        prov = PixabayImageProvider("pix-key", client=http)
        with pytest.raises(ProviderError, match="invalid or corrupt image"):
            prov.fetch("ocean", 0, tmp_path, 1080, 1920)
    assert not (tmp_path / "pixabay_img_8.jpg").exists()


# ---------------------------------------------------------------------------
# Finding #13: Consistent file import controls across remaining modules
# ---------------------------------------------------------------------------


def test_audio_analysis_and_rms_mix_reject_symlinks(tmp_path):
    real_wav = _make_wav(tmp_path / "real.wav")
    sym_wav = tmp_path / "sym.wav"
    sym_wav.symlink_to(real_wav)

    with pytest.raises(FileNotFoundError, match="symlinks"):
        detect_silence_gaps(sym_wav)

    with pytest.raises(RmsMixError, match="symlinks"):
        mix_voice_and_music_rms(sym_wav, real_wav, tmp_path / "out.wav")
    with pytest.raises(RmsMixError, match="symlinks"):
        mix_voice_and_music_rms(real_wav, sym_wav, tmp_path / "out.wav")


def test_presenter_portraits_rejects_symlink_source(tmp_path):
    img = _make_png(tmp_path / "real.png")
    sym = tmp_path / "sym.png"
    sym.symlink_to(img)

    store = PresenterPortraitStore(tmp_path / "data")
    consent = {"who": "Jane Owner", "when": "2026-11-01T00:00:00Z", "scope": "test", "confirmed": True}
    with pytest.raises(PresenterPortraitError, match="symlinks"):
        store.register_portrait(uuid.uuid4(), sym, name="Jane", consent_attestation=consent)


def test_f12_path_guard_unrooted_parent_symlink_and_portrait_manifest_symlink(tmp_path):
    from video_studio.path_guard import PathGuardError, reject_symlink_target, require_regular_file
    from video_studio.presenter_portraits import PresenterPortraitNotFoundError

    # Unrooted require_regular_file and reject_symlink_target must reject symlinked parent directories.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real_file = _make_png(real_dir / "photo.png")
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)

    with pytest.raises(PathGuardError, match="symlinks"):
        require_regular_file(link_dir / "photo.png", label="unrooted input")
    with pytest.raises(PathGuardError, match="symlinks"):
        reject_symlink_target(link_dir / "out.png", label="unrooted output")
    # Real non-symlink path still succeeds.
    assert require_regular_file(real_file, label="unrooted input") == real_file.resolve()

    # PresenterPortraitStore.get_portrait must reject a symlinked manifest.json.
    store = PresenterPortraitStore(tmp_path / "data")
    tid = uuid.uuid4()
    consent = {"who": "Jane Owner", "when": "2026-11-01T00:00:00Z", "scope": "test", "confirmed": True}
    portrait = store.register_portrait(tid, real_file, name="Jane", consent_attestation=consent, portrait_id="jane-1")

    manifest_path = portrait.image_path.parent / "manifest.json"
    external_manifest = tmp_path / "external_manifest.json"
    external_manifest.write_bytes(manifest_path.read_bytes())
    manifest_path.unlink()
    manifest_path.symlink_to(external_manifest)

    with pytest.raises(PresenterPortraitNotFoundError):
        store.get_portrait(tid, "jane-1")
    assert store.list_portraits(tid) == []


def test_r5_p2_9_download_public_https_to_file_streams_chunks_without_full_buffering(monkeypatch, tmp_path):
    """Round 5 P2 #9: file downloads stream chunks straight to a temp file, never calling the in-memory
    bytes helper, and abort mid-stream when max_bytes is exceeded."""
    monkeypatch.setattr(netguard, "_resolve", _fake_dns)

    chunks_read = 0

    class _ChunkedStream(httpx.SyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        def __iter__(self):
            nonlocal chunks_read
            for chunk in self._chunks:
                chunks_read += 1
                yield chunk

    payload_chunks = [b"chunk-1-", b"chunk-2-", b"chunk-3"]

    def ok_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ChunkedStream(payload_chunks))

    out_ok = tmp_path / "video.mp4"
    with httpx.Client(transport=httpx.MockTransport(ok_handler)) as http:
        res = netguard.download_public_https_to_file(
            "https://cdn.example.com/video.mp4",
            out_ok,
            max_bytes=1024,
            client=http,
            label="chunked test",
        )
    assert res == out_ok
    assert out_ok.read_bytes() == b"".join(payload_chunks)
    assert chunks_read == 3

    # Oversized stream aborts mid-stream without consuming trailing chunks or leaving a partial file.
    chunks_read = 0
    oversized = [b"a" * 6, b"b" * 6, b"c" * 6, b"d" * 6]

    def big_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_ChunkedStream(oversized))

    out_big = tmp_path / "too_big.mp4"
    with httpx.Client(transport=httpx.MockTransport(big_handler)) as http:
        with pytest.raises(ProviderError, match="exceeds 10 bytes"):
            netguard.download_public_https_to_file(
                "https://cdn.example.com/big.mp4",
                out_big,
                max_bytes=10,
                client=http,
                label="oversized stream",
            )
    assert chunks_read == 2
    assert not out_big.exists()
    assert list(tmp_path.glob(".too_big*")) == []
