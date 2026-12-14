"""Offline tests for G71 (presenter portraits), G72 (music selector), and G74 (RMS-relative mix)."""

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

from video_studio.music_selector import MusicSelector, MusicTrack
from video_studio.presenter_portraits import (
    PresenterPortraitError,
    PresenterPortraitNotFoundError,
    PresenterPortraitStore,
)
from video_studio.providers.fal import FalClient
from video_studio.rms_mix import mix_voice_and_music_rms, ratio_from_db
from video_studio.tools.base import ToolInputError
from video_studio.tools.generative import TalkingPhotoTool


def _make_png(path: Path, size=(128, 128), color=(90, 140, 210)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")
    return path


def _make_sine_wav(path: Path, *, freq: float, amplitude: int, duration_s: float = 1.0, rate: int = 24000) -> Path:
    n = int(round(duration_s * rate))
    frames = bytearray()
    for i in range(n):
        val = int(max(-32767, min(32767, amplitude * math.sin(2.0 * math.pi * freq * i / rate))))
        frames.extend(struct.pack("<h", val))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())
    return path


def _consent(who: str = "Alex Host") -> dict[str, object]:
    return {
        "who": who,
        "when": "2026-12-14T00:00:00Z",
        "scope": "talking presenter clips for tenant channel",
        "confirmed": True,
    }


# ---------------------------------------------------------------------------
# G71: Reusable custom presenter photos + TalkingPhotoTool integration
# ---------------------------------------------------------------------------


def test_g71_presenter_portrait_lifecycle_tenant_isolation_and_tamper(tmp_path: Path):
    store = PresenterPortraitStore(tmp_path / "data")
    tenant_a = str(uuid.uuid4())
    tenant_b = str(uuid.uuid4())
    src = _make_png(tmp_path / "host.png")

    portrait = store.register_portrait(
        tenant_a,
        src,
        name="Alex Studio Host",
        description="Front-facing studio portrait",
        consent_attestation=_consent(),
        portrait_id="alex-host",
    )
    assert portrait.portrait_id == "alex-host"
    assert len(store.list_portraits(tenant_a)) == 1
    assert store.list_portraits(tenant_b) == []

    # Cross-tenant lookup must fail with 404 semantics.
    with pytest.raises(PresenterPortraitNotFoundError):
        store.get_portrait(tenant_b, "alex-host")

    # Impersonation screening rejects public figures.
    with pytest.raises(PresenterPortraitError, match="blocked public figure"):
        store.register_portrait(tenant_a, src, name="Taylor Swift", consent_attestation=_consent())

    # Tampering with stored bytes fails integrity check.
    portrait.image_path.write_bytes(b"corrupted")
    with pytest.raises(PresenterPortraitNotFoundError, match="integrity"):
        store.get_portrait(tenant_a, "alex-host")

    assert store.delete_portrait(tenant_a, "alex-host") is True
    assert store.list_portraits(tenant_a) == []


def test_g71_talking_photo_tool_uses_saved_presenter_id_and_blocks_sadtalker(tmp_path: Path, monkeypatch):
    store = PresenterPortraitStore(tmp_path / "data")
    tenant_id = str(uuid.uuid4())
    src = _make_png(tmp_path / "host.png")
    store.register_portrait(
        tenant_id,
        src,
        name="Alex Host",
        consent_attestation=_consent(),
        portrait_id="alex-saved",
    )
    speech = _make_sine_wav(tmp_path / "speech.wav", freq=300.0, amplitude=8000, duration_s=1.0)

    # Mock FalClient + container disclosure helper so no network/mp4 encode needed.
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "request_id": "req-talk-1",
                    "status_url": "https://queue.fal.run/status/req-talk-1",
                    "response_url": "https://queue.fal.run/resp/req-talk-1",
                },
            )
        if url.endswith("/status/req-talk-1"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url.endswith("/resp/req-talk-1"):
            return httpx.Response(200, json={"video": {"url": "https://cdn.fal.media/talk.mp4"}})
        return httpx.Response(200, content=b"fake-mp4-bytes")

    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(
        "video_studio.tools.generative._embed_ai_disclosure_mp4",
        lambda raw, final, _meta: final.write_bytes(raw.read_bytes()),
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        fal_client = FalClient("fal-key", client=http, poll_interval_s=0.0)
        tool = TalkingPhotoTool(
            fal_client=fal_client,
            portrait_store=store,
            tenant_id=tenant_id,
        )

        # Blocked non-commercial models (SadTalker, LivePortrait) must still be refused.
        with pytest.raises(ToolInputError):
            tool.validate(
                {"audio": speech},
                {
                    "presenter_id": "alex-saved",
                    "consent_attestation": _consent(),
                    "provider": "fal",
                    "model": "fal-ai/sadtalker",
                },
            )

        out = tool.run(
            {"audio": speech},
            {
                "presenter_id": "alex-saved",
                "consent_attestation": _consent(),
                "provider": "fal",
            },
            tmp_path / "talk_out",
        )

    assert out.data["presenter_id"] == "alex-saved"
    assert out.files[0].is_file()


# ---------------------------------------------------------------------------
# G72: Local music selection, genre catalog fallback download & cache
# ---------------------------------------------------------------------------


def test_g72_music_selector_prefers_local_then_downloads_and_caches_genre(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    cache_dir = tmp_path / "cache"
    local_dir = tmp_path / "local_music"
    local_track = _make_sine_wav(local_dir / "lofi" / "my_lofi.wav", freq=220.0, amplitude=3000)

    selector = MusicSelector(cache_dir)
    picked_local = selector.select("lofi", local_dirs=[local_dir], seed="job-1")
    assert picked_local is not None
    assert picked_local.source == "local"
    assert picked_local.path == local_track

    # When no local file exists, download from rights-checked catalog and cache it.
    wav_payload = local_track.read_bytes()
    downloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        downloads.append(str(request.url))
        if str(request.url).endswith("first.wav"):
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, content=wav_payload)

    catalog = {
        "ambient": (
            MusicTrack(
                name="first",
                genre="ambient",
                url="https://cdn.example/first.wav",
                filename="first.wav",
                license="CC0",
                commercial_use=True,
                source="pixabay",
                attribution="Studio Audio",
            ),
            MusicTrack(
                name="second",
                genre="ambient",
                url="https://cdn.example/second.wav",
                filename="second.wav",
                license="CC0",
                commercial_use=True,
                source="pixabay",
                attribution="Studio Audio",
            ),
        )
    }

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        net_selector = MusicSelector(cache_dir, catalog=catalog, client=client)
        first_pick = net_selector.select("ambient", seed="fixed-seed")
        second_pick = net_selector.select("ambient", seed="fixed-seed")

    assert first_pick is not None
    assert first_pick.source == "catalog_download"
    assert first_pick.path.is_file()
    assert second_pick is not None
    assert second_pick.source == "cache"
    assert second_pick.path == first_pick.path

    # Procedural fallback when downloads are disabled and cache is empty.
    offline_selector = MusicSelector(tmp_path / "empty_cache", catalog={})
    proc = offline_selector.select("cinematic", allow_download=False, duration_s=1.5)
    assert proc is not None
    assert proc.source == "procedural"
    assert proc.path.is_file()


# ---------------------------------------------------------------------------
# G74: RMS-relative voice + music mix (WAV + AAC)
# ---------------------------------------------------------------------------


def test_g74_rms_relative_mix_scales_music_and_emits_wav_and_m4a(tmp_path: Path):
    voice = _make_sine_wav(tmp_path / "voice.wav", freq=440.0, amplitude=12000, duration_s=1.5)
    music = _make_sine_wav(tmp_path / "music.wav", freq=220.0, amplitude=24000, duration_s=0.5)  # shorter -> looped

    out_wav = tmp_path / "mixed.wav"
    out_m4a = tmp_path / "mixed.m4a"
    result = mix_voice_and_music_rms(
        voice,
        music,
        out_wav,
        out_m4a=out_m4a,
        music_ratio=0.05,
    )

    assert result.wav_path.is_file()
    assert result.m4a_path == out_m4a and out_m4a.is_file() and out_m4a.stat().st_size > 0
    assert result.voice_rms > 0
    assert result.music_rms > result.voice_rms
    # Music was twice as loud as voice, so scaling to 5% of voice RMS -> ~0.025 scale factor.
    assert result.music_scale == pytest.approx(0.025, rel=0.05)
    assert result.achieved_relative_db == pytest.approx(-26.02, abs=0.2)
    assert result.duration_s == pytest.approx(1.5, abs=0.05)

    # Verify relative_db option matches music_ratio.
    assert ratio_from_db(-20.0) == pytest.approx(0.1)
    out_wav2 = tmp_path / "mixed_db.wav"
    res2 = mix_voice_and_music_rms(voice, music, out_wav2, relative_db=-20.0)
    assert res2.target_ratio == pytest.approx(0.1)
    assert res2.achieved_relative_db == pytest.approx(-20.0, abs=0.2)


# ---------------------------------------------------------------------------
# Finding #15: Explicit consent, registered TalkingPhotoTool tenant binding, conflicting inputs
# ---------------------------------------------------------------------------


def test_f15_registered_talking_photo_missing_consent_and_conflicting_inputs(tmp_path: Path):
    from video_studio.characters import _char_dir
    from video_studio.config import Settings
    from video_studio.presenter_portraits import _validate_consent
    from video_studio.tools.registry import get_tool

    # 1. Omitting `confirmed` must be rejected (never defaulted to True).
    with pytest.raises(PresenterPortraitError, match="confirmed must be True"):
        _validate_consent({"who": "Alex Host", "when": "2026-12-14T00:00:00Z", "scope": "test"})

    tenant_id = uuid.uuid4()
    other_tenant = uuid.uuid4()
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    store = PresenterPortraitStore(settings.data_dir)
    src = _make_png(tmp_path / "host.png")
    speech = _make_sine_wav(tmp_path / "speech.wav", freq=300.0, amplitude=8000, duration_s=1.0)
    store.register_portrait(tenant_id, src, name="Alex Host", consent_attestation=_consent(), portrait_id="alex-reg")

    # 2. Registered tool bound to tenant resolves saved portrait without manual store injection.
    reg_tool = get_tool("talking-photo", tenant_id=tenant_id, settings=settings)
    reg_tool.validate({"audio": speech}, {"presenter_id": "alex-reg", "consent_attestation": _consent()})

    # Cross-tenant registered tool cannot see tenant_id's portrait.
    other_tool = get_tool("talking-photo", tenant_id=other_tenant, settings=settings)
    with pytest.raises(ToolInputError):
        other_tool.validate({"audio": speech}, {"presenter_id": "alex-reg", "consent_attestation": _consent()})

    # 3. Registered tool also resolves Studio's character store portrait by UUID for the bound tenant.
    char_id = uuid.uuid4()
    cdir = _char_dir(settings.data_dir, tenant_id, char_id)
    cdir.mkdir(parents=True, exist_ok=True)
    _make_png(cdir / "portrait.png")
    reg_tool.validate({"audio": speech}, {"presenter_id": str(char_id), "consent_attestation": _consent()})

    # 4. Supplying BOTH inputs.image and params.presenter_id must be rejected.
    with pytest.raises(ToolInputError) as exc_conflict:
        reg_tool.validate(
            {"image": src, "audio": speech},
            {"presenter_id": "alex-reg", "consent_attestation": _consent()},
        )
    assert any("not both" in e["message"] for e in exc_conflict.value.errors)


# ---------------------------------------------------------------------------
# Finding #17: Explicit music rights, verified cache hits, and materialize wiring
# ---------------------------------------------------------------------------


def test_f17_music_rights_unapproved_entry_invalid_cache_and_materialize_wire(tmp_path: Path):
    from video_studio.config import Settings
    from video_studio.provider_materialize import materialize_provider_clip
    from video_studio.render_spec import ProviderRef

    # 1. Default MusicTrack must NOT be commercial-approved.
    unapproved = MusicTrack(
        name="mystery",
        genre="ambient",
        url="https://cdn.example/mystery.mp3",
        filename="mystery.mp3",
    )
    assert unapproved.commercial_use is False
    assert unapproved.is_rights_approved() is False

    cache = tmp_path / "cache"
    cache.mkdir()
    # Drop an unverified file into cache: even if nonempty, must NOT be returned as a cache hit.
    (cache / "approved.wav").write_bytes(b"not valid audio bytes at all")
    approved = MusicTrack(
        name="approved-track",
        genre="ambient",
        url="https://cdn.example/approved.wav",
        filename="approved.wav",
        license="CC0",
        commercial_use=True,
        source="pixabay",
        attribution="Artist Name",
    )
    sel = MusicSelector(cache, catalog={"ambient": (unapproved, approved)})
    assert sel.select("ambient", allow_download=False, allow_procedural_fallback=False) is None

    # Even a valid WAV without a matching verified .meta.json sidecar must NOT inherit catalog rights.
    _make_sine_wav(cache / "approved.wav", freq=220.0, amplitude=3000, duration_s=0.5)
    assert sel.select("ambient", allow_download=False, allow_procedural_fallback=False) is None

    # 2. Materializing genre music through provider_materialize wires MusicSelector + procedural bed generator.
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    mat = materialize_provider_clip(
        ProviderRef(kind="music", name="music_selector", params={"genre": "cinematic"}),
        clip_kind="audio",
        dest_dir=tmp_path / "mat_out",
        dest_stem="bed",
        width=1080,
        height=1920,
        duration_ms=2000,
        settings=settings,
        cache_dir=tmp_path / "mat_cache",
    )
    assert mat.path.is_file() and mat.path.stat().st_size > 44
    assert mat.cost_usd == 0.0


# ---------------------------------------------------------------------------
# Finding #20: Render graph uses relative RMS gain, loops short music, handles silence
# ---------------------------------------------------------------------------


def test_f20_render_graph_uses_relative_rms_gain_loops_short_music_and_handles_silence(tmp_path: Path):
    import array
    import hashlib
    import subprocess

    from video_studio.render import _ffmpeg, render
    from video_studio.rms_mix import compute_relative_music_gain_db, measure_rms
    from video_studio.timeline import Asset, AudioClip, EffectAsset, Effects, MusicFx, Provenance, Timeline, VisualClip

    def _sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def _render_and_measure_rms(voice_wav: Path, music_wav: Path, tag: str) -> tuple[float, float]:
        job = tmp_path / f"job_{tag}"
        job.mkdir(parents=True, exist_ok=True)
        bg = _make_png(job / "bg.png", size=(360, 640))
        v_copy = job / "voice.wav"
        m_copy = job / "music.wav"
        v_copy.write_bytes(voice_wav.read_bytes())
        m_copy.write_bytes(music_wav.read_bytes())

        prov = Provenance(source="test", license="CC0")
        tl = Timeline(
            width=360,
            height=640,
            fps=15,
            duration_ms=2500,
            assets=[
                Asset(id="v0", kind="image", path="bg.png", sha256=_sha(bg), provenance=prov),
                Asset(id="a0", kind="audio", path="voice.wav", sha256=_sha(v_copy), provenance=prov),
            ],
            items=[
                VisualClip(asset_id="v0", start_ms=0, duration_ms=2500, motion="none"),
                AudioClip(asset_id="a0", start_ms=0, duration_ms=2500),
            ],
            effects=Effects(
                seed=f"rms-{tag}",
                assets=[EffectAsset(id="m0", kind="music", path="music.wav", sha256=_sha(m_copy), provenance=prov)],
                music=MusicFx(asset_id="m0", offset_ms=0, gain_db=-18.0, duck=False, relative_rms_db=-20.0),
            ),
        )
        out_mp4 = job / "out.mp4"
        render(tl, job, job / "work", out_mp4, effects_root=job)
        assert out_mp4.is_file()

        # Decode rendered audio tail (1.5s..2.4s, beyond short 0.5s music length!) to verify looping + level.
        raw = subprocess.check_output(
            [
                _ffmpeg(),
                "-v",
                "error",
                "-i",
                str(out_mp4),
                "-ac",
                "1",
                "-ar",
                "24000",
                "-f",
                "s16le",
                "pipe:1",
            ]
        )
        samples = array.array("h")
        samples.frombytes(raw)
        mid = samples[24000 : int(24000 * 2.0)]
        return measure_rms(samples), measure_rms(mid)

    # Short 0.5s music track (must loop across 2.5s video!).
    short_music = _make_sine_wav(tmp_path / "short_music.wav", freq=220.0, amplitude=16000, duration_s=0.5)
    loud_voice = _make_sine_wav(tmp_path / "loud_voice.wav", freq=440.0, amplitude=16000, duration_s=2.5)
    quiet_voice = _make_sine_wav(tmp_path / "quiet_voice.wav", freq=440.0, amplitude=4000, duration_s=2.5)
    silent_voice = _make_sine_wav(tmp_path / "silent_voice.wav", freq=440.0, amplitude=0, duration_s=2.5)

    # Verify measured gain adapts cleanly to input level (loud voice -> ~12 dB higher music gain than quiet voice).
    gain_loud = compute_relative_music_gain_db(loud_voice, short_music, relative_db=-20.0)
    gain_quiet = compute_relative_music_gain_db(quiet_voice, short_music, relative_db=-20.0)
    assert gain_loud - gain_quiet == pytest.approx(12.04, abs=0.5)

    rms_loud, _ = _render_and_measure_rms(loud_voice, short_music, "loud")
    rms_quiet, _ = _render_and_measure_rms(quiet_voice, short_music, "quiet")
    rms_silent, rms_silent_tail = _render_and_measure_rms(silent_voice, short_music, "silent")

    assert rms_loud > rms_quiet > 0
    # In the silent-voice render, the short 0.5s music track must still be audible between 1.0s and 2.0s (looped!).
    assert rms_silent > 100.0
    assert rms_silent_tail > 100.0
