"""Offline tests for G71 (presenter portraits) and G74 (RMS-relative mix)."""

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


def test_f15_registered_talking_photo_missing_consent_and_conflicting_inputs(tmp_path: Path, monkeypatch):
    from video_studio.characters import _char_dir, add_character_reference, create_character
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

    # 3. Finding #13: Registered tool resolves Studio's REAL Character store (`references/<ref_id>.png`)
    #    with tenant isolation, consent attestation verification, and SHA-256 integrity checking.
    char = create_character(
        settings.data_dir,
        tenant_id,
        name="Studio Host",
        kind="photo_reference",
        depicts_real_person=True,
        consent_attestation=_consent("Studio Host"),
    )
    # Character with no reference yet must be rejected cleanly.
    with pytest.raises(ToolInputError) as exc_noref:
        reg_tool.validate(
            {"audio": speech}, {"presenter_id": str(char.character_id), "consent_attestation": _consent()}
        )
    assert any("no stored reference" in e["message"] for e in exc_noref.value.errors)

    char = add_character_reference(
        settings.data_dir,
        tenant_id,
        char.character_id,
        src.read_bytes(),
        filename="host.png",
        label="front",
    )
    assert len(char.references) == 1
    reg_tool.validate({"audio": speech}, {"presenter_id": str(char.character_id), "consent_attestation": _consent()})

    # Cross-tenant character UUID must be rejected.
    with pytest.raises(ToolInputError):
        other_tool.validate(
            {"audio": speech},
            {"presenter_id": str(char.character_id), "consent_attestation": _consent()},
        )

    # End-to-end execution with a real Studio character reference through TalkingPhotoTool.
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "request_id": "req-char-1",
                    "status_url": "https://queue.fal.run/status/req-char-1",
                    "response_url": "https://queue.fal.run/resp/req-char-1",
                },
            )
        if url.endswith("/status/req-char-1"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if url.endswith("/resp/req-char-1"):
            return httpx.Response(200, json={"video": {"url": "https://cdn.fal.media/char.mp4"}})
        return httpx.Response(200, content=b"fake-char-mp4-bytes")

    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])
    monkeypatch.setattr(
        "video_studio.tools.generative._embed_ai_disclosure_mp4",
        lambda raw, final, _meta: final.write_bytes(raw.read_bytes()),
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        fal_client = FalClient("fal-key", client=http, poll_interval_s=0.0)
        run_tool = TalkingPhotoTool(
            fal_client=fal_client,
            tenant_id=str(tenant_id),
            settings=settings,
        )
        res = run_tool.run(
            {"audio": speech},
            {"presenter_id": str(char.character_id), "consent_attestation": _consent(), "provider": "fal"},
            tmp_path / "char_talk_out",
        )
    assert res.data["presenter_id"] == str(char.character_id)
    assert res.files[0].is_file()

    # Tampering with stored character reference bytes must fail SHA-256 integrity check.
    ref = char.references[0]
    ref_path = (
        _char_dir(settings.data_dir, tenant_id, char.character_id)
        / "references"
        / (f"{ref.reference_id}{ref.canonical_ext}")
    )
    ref_path.write_bytes(b"tampered-image-bytes")
    with pytest.raises(ToolInputError) as exc_tamper:
        reg_tool.validate(
            {"audio": speech}, {"presenter_id": str(char.character_id), "consent_attestation": _consent()}
        )
    assert any("SHA-256" in e["message"] for e in exc_tamper.value.errors)

    # 4. Supplying BOTH inputs.image and params.presenter_id must be rejected.
    with pytest.raises(ToolInputError) as exc_conflict:
        reg_tool.validate(
            {"image": src, "audio": speech},
            {"presenter_id": "alex-reg", "consent_attestation": _consent()},
        )
    assert any("not both" in e["message"] for e in exc_conflict.value.errors)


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


def test_f20_render_graph_honors_audio_clip_gain_db_and_multi_clip_mix(tmp_path: Path):
    """Finding #20: relative_rms_db must measure the actual rendered speech mix (including gain_db & multiple clips)."""
    import array
    import hashlib
    import subprocess

    from video_studio.render import _ffmpeg, render
    from video_studio.timeline import Asset, AudioClip, EffectAsset, Effects, MusicFx, Provenance, Timeline, VisualClip

    def _sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    def _measure_achieved_db(voice_gain_db: float, tag: str) -> float:
        job = tmp_path / f"job_{tag}"
        job.mkdir(parents=True, exist_ok=True)
        bg = _make_png(job / "bg.png", size=(360, 640))
        vo = _make_sine_wav(job / "v.wav", freq=440.0, amplitude=11000, duration_s=3.0)
        mu = _make_sine_wav(job / "m.wav", freq=220.0, amplitude=12000, duration_s=0.5)
        prov = Provenance(source="test", license="CC0")
        tl = Timeline(
            width=360,
            height=640,
            fps=15,
            duration_ms=3000,
            assets=[
                Asset(id="v", kind="image", path="bg.png", sha256=_sha(bg), provenance=prov),
                Asset(id="a", kind="audio", path="v.wav", sha256=_sha(vo), provenance=prov),
            ],
            items=[
                VisualClip(asset_id="v", start_ms=0, duration_ms=3000, motion="none"),
                AudioClip(asset_id="a", start_ms=0, duration_ms=3000, gain_db=voice_gain_db),
            ],
            effects=Effects(
                seed=f"rms-gain-{tag}",
                assets=[EffectAsset(id="m", kind="music", path="m.wav", sha256=_sha(mu), provenance=prov)],
                music=MusicFx(asset_id="m", offset_ms=0, duck=False, relative_rms_db=-20.0),
            ),
        )
        out = render(tl, job, job / "work", job / "out.mp4", effects_root=job)
        raw = subprocess.check_output(
            [_ffmpeg(), "-v", "error", "-i", str(out), "-ac", "1", "-ar", "24000", "-f", "s16le", "pipe:1"]
        )
        # Analyze steady-state 0.8s..1.3s (after 0.6s music fade-in, before 1.5s fade-out).
        buf = array.array("h", raw)[19200:31200]

        def _tone_amp(freq: float) -> float:
            k = 2.0 * math.pi * freq / 24000.0
            re_sum = sum(x * math.cos(i * k) for i, x in enumerate(buf))
            im_sum = sum(x * math.sin(i * k) for i, x in enumerate(buf))
            return math.hypot(re_sum, im_sum) * 2.0 / len(buf)

        return 20.0 * math.log10(_tone_amp(220.0) / _tone_amp(440.0))

    assert _measure_achieved_db(0.0, "g0") == pytest.approx(-20.0, abs=1.0)
    assert _measure_achieved_db(-12.0, "g12") == pytest.approx(-20.0, abs=1.0)

    # Also verify multi-clip timeline where a second clip carries speech after a quiet first clip.
    job_multi = tmp_path / "job_multi"
    job_multi.mkdir(parents=True, exist_ok=True)
    bg = _make_png(job_multi / "bg.png", size=(360, 640))
    quiet_intro = _make_sine_wav(job_multi / "intro.wav", freq=440.0, amplitude=0, duration_s=1.0)
    main_speech = _make_sine_wav(job_multi / "main.wav", freq=440.0, amplitude=11000, duration_s=2.0)
    mu = _make_sine_wav(job_multi / "m.wav", freq=220.0, amplitude=12000, duration_s=0.5)
    prov = Provenance(source="test", license="CC0")
    tl_multi = Timeline(
        width=360,
        height=640,
        fps=15,
        duration_ms=3000,
        assets=[
            Asset(id="v", kind="image", path="bg.png", sha256=_sha(bg), provenance=prov),
            Asset(id="a0", kind="audio", path="intro.wav", sha256=_sha(quiet_intro), provenance=prov),
            Asset(id="a1", kind="audio", path="main.wav", sha256=_sha(main_speech), provenance=prov),
        ],
        items=[
            VisualClip(asset_id="v", start_ms=0, duration_ms=3000, motion="none"),
            AudioClip(asset_id="a0", start_ms=0, duration_ms=1000, gain_db=0.0),
            AudioClip(asset_id="a1", start_ms=1000, duration_ms=2000, gain_db=-6.0),
        ],
        effects=Effects(
            seed="rms-multi",
            assets=[EffectAsset(id="m", kind="music", path="m.wav", sha256=_sha(mu), provenance=prov)],
            music=MusicFx(asset_id="m", offset_ms=0, duck=False, relative_rms_db=-20.0),
        ),
    )
    out_multi = render(tl_multi, job_multi, job_multi / "work", job_multi / "out.mp4", effects_root=job_multi)
    raw_multi = subprocess.check_output(
        [_ffmpeg(), "-v", "error", "-i", str(out_multi), "-ac", "1", "-ar", "24000", "-f", "s16le", "pipe:1"]
    )
    # Sample 1.05s..1.45s (during a1 speech, before 1.5s music fade-out).
    buf_m = array.array("h", raw_multi)[25200:34800]

    def _amp_m(freq: float) -> float:
        k = 2.0 * math.pi * freq / 24000.0
        return (
            math.hypot(
                sum(x * math.cos(i * k) for i, x in enumerate(buf_m)),
                sum(x * math.sin(i * k) for i, x in enumerate(buf_m)),
            )
            * 2.0
            / len(buf_m)
        )

    assert 20.0 * math.log10(_amp_m(220.0) / _amp_m(440.0)) == pytest.approx(-20.0, abs=1.0)


def test_r5_p1_3_prior_portrait_survives_manifest_write_failure(tmp_path: Path, monkeypatch):
    """Round 5 P1 #3: a failed portrait update must leave the prior portrait image and manifest intact."""
    tid = uuid.uuid4()
    store = PresenterPortraitStore(tmp_path / "data")
    blue = _make_png(tmp_path / "blue.png", size=(128, 128), color=(20, 60, 220))
    green = _make_png(tmp_path / "green.png", size=(128, 128), color=(20, 200, 60))

    before = store.register_portrait(
        tid,
        blue,
        name="Studio Host",
        portrait_id="host",
        consent_attestation=_consent(),
    )
    original_bytes = before.image_path.read_bytes()

    def fail_replace(*_args, **_kwargs):
        raise OSError("mock write failure")

    with monkeypatch.context() as mp:
        mp.setattr("video_studio.presenter_portraits.os.replace", fail_replace)
        with pytest.raises(OSError, match="mock write failure"):
            store.register_portrait(
                tid,
                green,
                name="Studio Host",
                portrait_id="host",
                consent_attestation=_consent(),
            )

    assert before.image_path.read_bytes() == original_bytes
    loaded = store.get_portrait(tid, "host")
    assert loaded.sha256 == before.sha256
    assert loaded.image_path == before.image_path

    # A subsequent healthy update succeeds, swaps to the new digest, and cleans up the old image file.
    updated = store.register_portrait(
        tid,
        green,
        name="Studio Host",
        portrait_id="host",
        consent_attestation=_consent(),
    )
    assert updated.sha256 != before.sha256
    assert store.get_portrait(tid, "host").sha256 == updated.sha256
    assert not before.image_path.exists()


def test_r5_p2_5_standalone_rms_mix_measures_only_mixed_and_looped_music(tmp_path: Path):
    """Round 5 P2 #5: standalone RMS mix must measure the exact music samples mixed (including
    truncation of unmixed music tails and looped partial tails) so saved WAV matches reported dB."""
    import array as _array

    def _tone(freq: float, amp: int, n_samples: int) -> list[int]:
        return [round(amp * math.sin(2.0 * math.pi * freq * k / 24000.0)) for k in range(n_samples)]

    def _write_pcm(path: Path, samples: list[int]) -> Path:
        with wave.open(str(path), "wb") as wf:
            wf.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
            wf.writeframes(_array.array("h", samples).tobytes())
        return path

    def _read_pcm(path: Path) -> _array.array:
        with wave.open(str(path), "rb") as wf:
            return _array.array("h", wf.readframes(wf.getnframes()))

    # 1. Music with a louder unmixed second half must yield the same measured level as the 1s music.
    voice_1s = _tone(440.0, 8000, 24000)
    voice_1s_wav = _write_pcm(tmp_path / "speech_1s.wav", voice_1s)
    music_1s = _tone(220.0, 2000, 24000)
    for label, bed in [("exact", music_1s), ("long_tail", music_1s + _tone(220.0, 20000, 24000))]:
        out = mix_voice_and_music_rms(
            voice_1s_wav,
            _write_pcm(tmp_path / f"{label}.wav", bed),
            tmp_path / f"{label}_mixed.wav",
            relative_db=-20.0,
        )
        samples = _read_pcm(out.wav_path)
        assert len(samples) == len(voice_1s) and out.clipped_samples == 0
        measured_db = 10.0 * math.log10(
            sum((x - y) ** 2 for x, y in zip(samples, voice_1s, strict=True)) / sum(y * y for y in voice_1s)
        )
        assert measured_db == pytest.approx(out.achieved_relative_db, abs=0.25)
        assert measured_db == pytest.approx(-20.0, abs=0.25)

    # 2. Looped music with a louder second half + final partial loop (1.5s voice over 1.0s music).
    voice_15s = _tone(440.0, 8000, 36000)
    voice_15s_wav = _write_pcm(tmp_path / "speech_15s.wav", voice_15s)
    uneven_loop = _tone(220.0, 1500, 12000) + _tone(220.0, 15000, 12000)
    out_loop = mix_voice_and_music_rms(
        voice_15s_wav,
        _write_pcm(tmp_path / "uneven_loop.wav", uneven_loop),
        tmp_path / "loop_mixed.wav",
        relative_db=-20.0,
    )
    samples_loop = _read_pcm(out_loop.wav_path)
    assert len(samples_loop) == len(voice_15s) and out_loop.clipped_samples == 0
    measured_loop_db = 10.0 * math.log10(
        sum((x - y) ** 2 for x, y in zip(samples_loop, voice_15s, strict=True)) / sum(y * y for y in voice_15s)
    )
    assert measured_loop_db == pytest.approx(out_loop.achieved_relative_db, abs=0.25)
    assert measured_loop_db == pytest.approx(-20.0, abs=0.25)


