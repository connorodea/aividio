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
from video_studio.director.expand_shots import SectionExpansionSpec, expand_section_shots
from video_studio.presenter_portraits import PresenterPortraitError, PresenterPortraitStore
from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.hosted_tts import _reference_data_uri
from video_studio.providers.openai_images import OpenAIImageProvider
from video_studio.providers.pixabay import PixabayImageProvider
from video_studio.providers.replicate_whisper import ReplicateWhisperAligner
from video_studio.rms_mix import RmsMixError, mix_voice_and_music_rms
from video_studio.timeline import Provenance
from video_studio.voice_cloning import VoicePolicyError, clone_voice_on_provider, delete_voice_on_provider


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


def test_openai_image_rejects_redirect_to_private_host(monkeypatch, tmp_path):
    from video_studio.providers import openai_images

    monkeypatch.setattr(openai_images, "APPROVED_MODELS", frozenset({"gpt-image-1"}))
    monkeypatch.setattr(netguard, "_resolve", _fake_dns)
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host or "")
        if request.method == "GET" and request.url.path == "/v1/models/gpt-image-1":
            return httpx.Response(200, json={"id": "gpt-image-1"})
        if request.url.path == "/v1/images/generations":
            return httpx.Response(200, json={"data": [{"url": "https://cdn.example.com/img.png"}]})
        if request.url.host == "cdn.example.com":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret.png"})
        raise AssertionError(f"must never contact redirected private host {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
        prov = OpenAIImageProvider("test-key", model="gpt-image-1", client=http)
        with pytest.raises(ProviderError, match="non-public address"):
            prov.generate("sunset", output_path=tmp_path / "out.png")

    assert "127.0.0.1" not in seen_hosts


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
        if request.url.host == "cdn.pixabay.com":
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


def test_expand_shots_rejects_symlink_and_oversized_stills(tmp_path):
    outside_img = _make_png(tmp_path / "outside.png")

    class FakeImageProvider:
        def fetch(self, prompt: str, idx: int, out_dir: Path, w: int, h: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            sym = out_dir / f"sym_{idx}.png"
            sym.symlink_to(outside_img)
            return MediaResult(path=sym, kind="image", provenance=Provenance(source="fake", license="MIT"))

    res = expand_section_shots(
        SectionExpansionSpec(
            section_index=1,
            topic="city",
            image_prompts=("city",),
            target_stock_clips=0,
            target_generated_stills=1,
            max_file_bytes=1024 * 1024,
        ),
        tmp_path / "out",
        image_provider=FakeImageProvider(),
    )
    assert res.animated_still_clips == ()
    assert any("symlinks" in e for e in res.skipped_errors)

    class OversizedImageProvider:
        def fetch(self, prompt: str, idx: int, out_dir: Path, w: int, h: int) -> MediaResult:
            out_dir.mkdir(parents=True, exist_ok=True)
            p = _make_png(out_dir / f"big_{idx}.png")
            return MediaResult(path=p, kind="image", provenance=Provenance(source="fake", license="MIT"))

    res_big = expand_section_shots(
        SectionExpansionSpec(
            section_index=2,
            topic="city",
            image_prompts=("city",),
            target_stock_clips=0,
            target_generated_stills=1,
            max_file_bytes=10,
        ),
        tmp_path / "out2",
        image_provider=OversizedImageProvider(),
    )
    assert res_big.animated_still_clips == ()
    assert any("exceeds" in e for e in res_big.skipped_errors)


def test_hosted_tts_and_replicate_whisper_reject_symlinks_and_non_audio(tmp_path):
    wav = _make_wav(tmp_path / "sample.wav")
    sym = tmp_path / "sym.wav"
    sym.symlink_to(wav)

    with pytest.raises(ProviderError, match="symlinks"):
        _reference_data_uri(sym)

    aligner = ReplicateWhisperAligner("rep-token")
    with pytest.raises(ProviderError, match="symlinks"):
        aligner.words(sym)

    txt = tmp_path / "not_audio.wav"
    txt.write_text("definitely not audio")
    with pytest.raises(ProviderError, match="invalid audio"):
        aligner.words(txt)


def test_voice_cloning_sample_symlink_and_scoped_delete(tmp_path):
    wav = _make_wav(tmp_path / "sample.wav", duration_s=3.5)
    sym = tmp_path / "sym.wav"
    sym.symlink_to(wav)

    consent = {"who": "Jane Owner", "when": "2026-11-01T00:00:00Z", "scope": "test", "confirmed": True}
    with pytest.raises(VoicePolicyError, match="symlinks"):
        clone_voice_on_provider(
            "replicate",
            name="Owner",
            audio_samples=[sym],
            consent_attestation=consent,
            api_key="rep-tok",
        )

    # Scoped deletion must refuse to delete a directory outside custody_root or with mismatched name.
    custody = tmp_path / "custody"
    custody.mkdir()
    victim = tmp_path / "victim_dir"
    victim.mkdir()
    (victim / "keep.txt").write_text("important")

    with pytest.raises(VoicePolicyError, match="outside custody_root|does not match"):
        delete_voice_on_provider("local", "local_clone_abc", local_dir=victim, custody_root=custody)
    assert (victim / "keep.txt").is_file()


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
