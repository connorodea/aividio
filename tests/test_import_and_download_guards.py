"""Regression tests for Findings #13 (file import controls) and #14 (bounded HTTPS downloader & image verification)."""

from __future__ import annotations

import io
import json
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
from video_studio.director.model_router import SectionModelRouter
from video_studio.music_selector import MusicSelector, MusicTrack
from video_studio.path_guard import PathGuardError
from video_studio.presenter_portraits import PresenterPortraitError, PresenterPortraitStore
from video_studio.providers import netguard
from video_studio.providers.base import MediaResult, ProviderError
from video_studio.providers.hosted_tts import _reference_data_uri
from video_studio.providers.openai_images import OpenAIImageProvider
from video_studio.providers.pixabay import PixabayImageProvider
from video_studio.providers.replicate_whisper import ReplicateWhisperAligner
from video_studio.rms_mix import RmsMixError, mix_voice_and_music_rms
from video_studio.stage_runner import StageCheckpointError, StageContext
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


def test_music_selector_rejects_redirect_to_private_host(monkeypatch, tmp_path):
    monkeypatch.setattr(netguard, "_resolve", _fake_dns)
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host or "")
        if request.url.host == "cdn.example.com":
            return httpx.Response(302, headers={"Location": "https://internal.local/music.wav"})
        raise AssertionError(f"must never contact {request.url}")

    track = MusicTrack(
        name="Calm Bed",
        genre="ambient",
        url="https://cdn.example.com/calm.wav",
        filename="calm.wav",
        license="CC0",
        commercial_use=True,
        source="pixabay",
        attribution="Studio",
    )
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
        selector = MusicSelector(tmp_path / "cache", catalog={"ambient": (track,)}, client=http)
        res = selector.select("ambient", allow_download=True, allow_procedural_fallback=False)
    assert res is None
    assert "internal.local" not in seen_hosts


# ---------------------------------------------------------------------------
# Finding #13: Consistent file import controls across all 10 modules
# ---------------------------------------------------------------------------


def test_stage_runner_rejects_symlink_escape_and_missing_digest(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    work = tmp_path / "work"
    work.mkdir()
    link = work / "link.txt"
    link.symlink_to(outside)

    ctx = StageContext("job-1", work)
    with pytest.raises(StageCheckpointError, match="symlinks"):
        ctx.record_artifact("video_path", link)
    with pytest.raises(StageCheckpointError, match="escapes"):
        ctx.record_artifact("video_path", outside)

    good = work / "good.txt"
    good.write_text("ok")
    ctx.record_artifact("video_path", good)
    ckpt = ctx.save()

    # Stripping the digest from the checkpoint must be rejected on restore.
    raw = json.loads(ckpt.read_text(encoding="utf-8"))
    raw["artifact_digests"] = {}
    ckpt.write_text(json.dumps(raw), encoding="utf-8")

    restored = StageContext("job-1", work)
    with pytest.raises(StageCheckpointError, match="missing a SHA-256 digest"):
        restored.restore()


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


def test_model_router_rejects_symlink_source_image(tmp_path):
    img = _make_png(tmp_path / "real.png")
    sym = tmp_path / "sym.png"
    sym.symlink_to(img)

    router = SectionModelRouter()
    with pytest.raises(ValueError, match="symlinks"):
        router.generate_section(
            {"section_number": 1, "prompt": "forest", "source_image_path": str(sym)},
            tmp_path / "out",
            executors={"local": lambda spec, p, d, out, i: out},
        )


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
        clone_voice_on_provider("local", name="Owner", audio_samples=[sym], consent_attestation=consent)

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


def test_music_selector_rejects_invalid_genre_unsafe_filename_and_symlink_local(tmp_path):
    selector = MusicSelector(tmp_path / "cache", catalog={})
    with pytest.raises(PathGuardError, match="invalid|unsafe"):
        selector.select("../../etc", allow_download=False, allow_procedural_fallback=False)

    lib = tmp_path / "lib"
    lib.mkdir()
    outside = _make_wav(tmp_path / "outside.wav")
    (lib / "sym.wav").symlink_to(outside)
    res = selector.select("ambient", local_dirs=[lib], allow_download=False, allow_procedural_fallback=False)
    assert res is None

    # Unsafe filename in catalog must be skipped.
    bad_track = MusicTrack(
        name="Bad",
        genre="ambient",
        url="https://cdn.example.com/a.wav",
        filename="../escape.wav",
        license="CC0",
        commercial_use=True,
        source="pixabay",
        attribution="Studio",
    )
    sel_bad = MusicSelector(tmp_path / "cache", catalog={"ambient": (bad_track,)})
    assert sel_bad.select("ambient", allow_download=False, allow_procedural_fallback=False) is None
