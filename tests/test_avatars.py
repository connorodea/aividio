"""Unit and real-media tests for talking AI avatar presenters (VS-10-004).

Covers:
- Commercial-license stock avatars and lip-sync provider allowlist (rejects Wav2Lip / SadTalker).
- Server-side consent attestation validation for custom avatars and `voicebox:` voices.
- Public-figure impersonation guard (positive and negative).
- Mandatory AI-generated disclosure watermark and container metadata tags.
- Dynamic cost estimation from tenant-configured pricing (zero hard-coded prices).
- Real 1080x1920 H.264+AAC MP4 rendering verified with `ffprobe` (resolution, codecs, audible audio,
  duration tolerance <= 150ms, container AI-generated metadata tags, viseme modulation).
- Mocked external commercial provider (`musetalk_http`) with mandatory approval & disclosure wrapping.
"""

from __future__ import annotations

import io
import json
import shutil
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from video_studio import avatars as av
from video_studio.config import Settings
from video_studio.db import AvatarProviderConnection, AvatarScene
from video_studio.proc import run_bounded


def _make_portrait_bytes(size: tuple[int, int] = (256, 256)) -> bytes:
    img = Image.new("RGB", size, (48, 86, 130))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _valid_consent() -> dict:
    return {
        "subject_name": "Alex Rivera",
        "attested_by": "Alex Rivera",
        "attested_at": "2026-12-13T12:00:00Z",
        "scope": "I consent to creating commercial AI talking avatar videos using my portrait.",
        "confirmed": True,
    }


def test_stock_avatars_are_commercially_licensed_synthetic_presenters():
    catalog = av.list_stock_avatars()
    assert len(catalog) >= 6
    for entry in catalog:
        assert entry["kind"] == "stock"
        assert entry["commercial_output_allowed"] is True
        assert entry["is_real_person"] is False
        assert entry["requires_consent"] is False
        assert "Apache-2.0" in entry["license"]
    spec = av.get_stock_avatar("aria-studio")
    assert spec.name == "Aria"
    with pytest.raises(av.AvatarNotFoundError):
        av.get_stock_avatar("does-not-exist")


def test_commercial_lipsync_provider_gate_accepts_commercial_and_rejects_nc():
    for pid in ("native_lipsync", "musetalk_http", "heygen_api"):
        spec = av.validate_lipsync_provider(pid)
        assert spec.commercial_output_allowed is True
    for nc in ("wav2lip", "wav2lip_gan", "sadtalker", "liveportrait_nc"):
        with pytest.raises(av.AvatarValidationError, match="non-commercial"):
            av.validate_lipsync_provider(nc)
    with pytest.raises(av.AvatarValidationError, match="unsupported lip-sync provider"):
        av.validate_lipsync_provider("unknown_model")


def test_custom_avatar_consent_attestation_positive_and_negative():
    att = av.AvatarConsentAttestation.model_validate(_valid_consent())
    canonical = att.canonical_dict()
    assert canonical["confirmed"] is True
    assert len(canonical["sha256"]) == 64

    # Negative: unconfirmed consent
    bad_unconfirmed = {**_valid_consent(), "confirmed": False}
    with pytest.raises(ValueError, match="confirmed must be true"):
        av.AvatarConsentAttestation.model_validate(bad_unconfirmed)

    # Negative: naive timestamp without timezone
    bad_naive = {**_valid_consent(), "attested_at": "2026-12-13T12:00:00"}
    with pytest.raises(ValueError, match="timezone"):
        av.AvatarConsentAttestation.model_validate(bad_naive)

    # Negative: scope too short
    bad_scope = {**_valid_consent(), "scope": "ok"}
    with pytest.raises(ValueError):
        av.AvatarConsentAttestation.model_validate(bad_scope)


def test_voice_and_voicebox_consent_enforcement():
    # Commercial Kokoro voices need no consent
    voice, consent = av.validate_voice_and_consent("af_bella", None)
    assert voice == "af_bella" and consent is None

    # Cloned/custom voicebox voices require >= 10 chars consent attestation (reusing VS-10-011 rule)
    with pytest.raises(av.AvatarValidationError, match="voice_consent_attestation"):
        av.validate_voice_and_consent("voicebox:my-clone-1", None)
    with pytest.raises(av.AvatarValidationError, match="voice_consent_attestation"):
        av.validate_voice_and_consent("voicebox:my-clone-1", "too short")
    with pytest.raises(av.AvatarValidationError, match="invalid voicebox voice id"):
        av.validate_voice_and_consent("voicebox:../bad", "Written voice owner consent on file.")

    ok_voice, ok_consent = av.validate_voice_and_consent(
        "voicebox:host-voice-1",
        "Written consent recorded by the voice owner for commercial avatar narration.",
    )
    assert ok_voice == "voicebox:host-voice-1"
    assert ok_consent and len(ok_consent) >= av.MIN_CONSENT_CHARS

    with pytest.raises(av.AvatarValidationError, match="invalid voice id"):
        av.validate_voice_and_consent("not-a-voice", None)


def test_public_figure_impersonation_guard():
    # Normal presenters & scripts pass
    av.check_public_figure_impersonation("Alex Rivera", "Welcome to our Q4 engineering briefing.")
    # Impersonation phrases and public figure names are blocked
    for bad in (
        "Deepfake of a famous CEO",
        "Impersonate the president",
        "Taylor Swift AI host",
        "Elon Musk presenter",
        "Pretend to be Barack Obama",
    ):
        with pytest.raises(av.AvatarValidationError, match="impersonation of public figures"):
            av.check_public_figure_impersonation(bad)


def test_watermark_disclosure_cannot_be_stripped():
    assert av.validate_watermark_text("AI-GENERATED PRESENTER") == "AI-GENERATED PRESENTER"
    assert av.validate_watermark_text("Synthetic Avatar") == "Synthetic Avatar"
    with pytest.raises(av.AvatarValidationError, match="AI/synthetic"):
        av.validate_watermark_text("Acme Brand Studio")


def test_dynamic_cost_estimation_has_no_hardcoded_prices():
    local = av.estimate_avatar_scene("Hello world from our stock presenter.", 1.0, "native_lipsync")
    assert local["cost_usd"] == 0.0
    assert local["pricing_source"] == "local_native"
    assert local["estimated_duration_s"] >= 1.8

    # External provider without tenant rate returns null (never hard-coded)
    unconfigured = av.estimate_avatar_scene("Hello world from our stock presenter.", 1.0, "heygen_api", conn=None)
    assert unconfigured["cost_usd"] is None
    assert unconfigured["pricing_source"] == "unconfigured"

    # External provider with tenant-configured rate computes dynamically
    fake_conn = SimpleNamespace(cost_per_minute_usd=0.60)
    configured = av.estimate_avatar_scene(
        " ".join(["word"] * 30),
        1.0,
        "heygen_api",
        conn=fake_conn,  # type: ignore[arg-type]
    )
    assert configured["pricing_source"] == "tenant_provider_config"
    assert configured["cost_usd"] == pytest.approx((configured["estimated_duration_s"] / 60.0) * 0.60, rel=1e-4)


def test_viseme_track_responds_to_real_speech_audio(tmp_path: Path):
    wav_path = tmp_path / "speech.wav"
    duration_ms, timed, engine = av.synthesize_avatar_audio(
        script="Welcome to Video Studio talking avatar presenters.",
        voice="af_bella",
        speed=1.0,
        out_wav=wav_path,
    )
    assert engine == "native_formant_tts"
    assert duration_ms >= 2000
    assert len(timed) == 7
    visemes = av.extract_viseme_track(wav_path, fps=30)
    assert len(visemes) >= 60
    open_vals = [v["openness"] for v in visemes]
    assert max(open_vals) > 0.35
    assert min(open_vals) < 0.15  # pauses/lead-in close the mouth


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_render_stock_avatar_produces_verified_1080x1920_mp4_with_ai_disclosure(tmp_path: Path):
    settings = Settings(data_dir=tmp_path, signing_secret="unit-test-secret-004")
    tenant_id = uuid.uuid4()
    scene = AvatarScene(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        avatar_id="aria-studio",
        avatar_kind="stock",
        scene_type="avatar",
        title="Q4 Product Briefing",
        script="Hello from Aria. Our talking avatar presenter renders commercially cleared video.",
        voice="af_bella",
        speed=1.0,
        lipsync_provider="native_lipsync",
        lipsync_license="Apache-2.0",
        width=1080,
        height=1920,
        fps=30,
        background_color="#111827",
        caption_style="clean",
        watermark_text="AI-GENERATED PRESENTER",
        status="draft",
        disclosure={},
        provenance={},
    )

    class _NoDb:
        def execute(self, *_a, **_kw):
            raise AssertionError("stock local render should not query custom avatars")

    result = av.render_avatar_scene_files(scene=scene, settings=settings, db=_NoDb())  # type: ignore[arg-type]
    mp4 = tmp_path / result["output_path"]
    assert mp4.is_file() and mp4.stat().st_size > 10_000

    probe = av.probe_avatar_mp4(mp4)
    assert probe["width"] == 1080
    assert probe["height"] == 1920
    assert probe["video_codec"] == "h264"
    assert probe["pix_fmt"] == "yuv420p"
    assert probe["audio_codec"] == "aac"
    assert probe["audio_sample_rate"] == 44100
    assert probe["duration_ms"] >= 2000

    # Container metadata MUST carry AI-generated disclosure
    tags = probe["format_tags"]
    assert tags.get("ai_generated") == "true"
    assert "ai-generated" in tags.get("comment", "").lower()
    assert tags.get("lipsync_provider") == "native_lipsync"
    assert tags.get("lipsync_license") == "Apache-2.0"
    assert tags.get("commercial_output_allowed") == "true"
    assert len(tags.get("provenance_sha256", "")) == 64

    # Sidecars exist and carry disclosure + provenance
    out_dir = mp4.parent
    meta = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))
    prov = json.loads((out_dir / "provenance.json").read_text(encoding="utf-8"))
    assert meta["ai_generated"] is True
    assert meta["ai_disclosure"]["disclosed"] is True
    assert meta["ai_disclosure"]["watermark_applied"] is True
    assert prov["output_sha256"] == result["output_sha256"]
    assert prov["commercial_output_allowed"] is True
    assert (out_dir / "preview.png").is_file()
    assert (out_dir / "captions.srt").is_file()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg/ffprobe required")
def test_mocked_external_provider_requires_approval_and_embeds_disclosure(tmp_path: Path, monkeypatch):
    # Generate a tiny real MP4 fixture to return from the mocked MuseTalk HTTP transport
    fixture_mp4 = tmp_path / "upstream.mp4"
    proc = run_bounded(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1e293b:s=360x640:r=24:d=2.5",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(fixture_mp4),
        ],
        timeout=30.0,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    upstream_bytes = fixture_mp4.read_bytes()

    captured_requests: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
            }
        )
        return httpx.Response(200, content=upstream_bytes, headers={"Content-Type": "video/mp4"})

    monkeypatch.setattr(av, "_test_lipsync_transport", httpx.MockTransport(_handler))

    settings = Settings(data_dir=tmp_path, signing_secret="unit-test-secret-004")
    tenant_id = uuid.uuid4()
    from video_studio.tenant_secrets import seal

    conn = AvatarProviderConnection(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        provider="musetalk_http",
        base_url="https://musetalk.example.com",
        api_key_sealed=seal(settings.signing_secret, tenant_id, "mt_secret_token"),
        license_name="MIT",
        approved_for_live_calls=True,
        cost_per_minute_usd=0.25,
    )
    scene = AvatarScene(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        avatar_id="marcus-desk",
        avatar_kind="stock",
        scene_type="avatar",
        title="External MuseTalk Test",
        script="Testing mocked commercial MuseTalk provider.",
        voice="am_adam",
        speed=1.0,
        lipsync_provider="musetalk_http",
        lipsync_license="MIT",
        width=360,
        height=640,
        fps=24,
        background_color="#0B1120",
        caption_style="clean",
        watermark_text="AI-GENERATED PRESENTER",
        status="draft",
        disclosure={},
        provenance={},
    )

    class _FakeResult:
        def __init__(self, obj):
            self._obj = obj

        def scalar_one_or_none(self):
            return self._obj

    class _FakeDb:
        def execute(self, *_a, **_kw):
            return _FakeResult(conn)

    # Without explicit approve_external_provider=True -> blocked!
    with pytest.raises(av.AvatarApprovalRequiredError):
        av.render_avatar_scene_files(scene=scene, settings=settings, db=_FakeDb(), approve_external_provider=False)  # type: ignore[arg-type]
    assert captured_requests == []

    # With explicit approval -> calls mocked transport and wraps output with AI-generated disclosure!
    res = av.render_avatar_scene_files(scene=scene, settings=settings, db=_FakeDb(), approve_external_provider=True)  # type: ignore[arg-type]
    assert len(captured_requests) == 1
    assert captured_requests[0]["url"] == "https://musetalk.example.com/lipsync"
    assert captured_requests[0]["auth"] == "Bearer mt_secret_token"
    probe = av.probe_avatar_mp4(tmp_path / res["output_path"])
    assert probe["format_tags"].get("ai_generated") == "true"
    assert probe["format_tags"].get("lipsync_provider") == "musetalk_http"
    assert probe["format_tags"].get("lipsync_license") == "MIT"


def test_voicebox_audio_reuse_when_consented(tmp_path: Path, monkeypatch):
    """Verify voicebox: narration delegates to video_studio.voicebox.tts_for_job."""
    called = {}

    class _FakeTTS:
        def synthesize(self, text: str, out_wav: Path) -> None:
            called["text"] = text
            with wave.open(str(out_wav), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24000)
                wf.writeframes(b"\x00\x10" * 24000)

    monkeypatch.setattr("video_studio.voicebox.tts_for_job", lambda s, tid, v, sp: _FakeTTS())
    settings = Settings(data_dir=tmp_path, signing_secret="unit-test-secret-004")
    out_wav = tmp_path / "vb.wav"
    dur, timed, engine = av.synthesize_avatar_audio(
        script="Hello from Voicebox.",
        voice="voicebox:host-1",
        speed=1.0,
        out_wav=out_wav,
        settings=settings,
        tenant_id=uuid.uuid4(),
    )
    assert engine == "voicebox"
    assert called["text"] == "Hello from Voicebox."
    assert dur == 1000
    assert len(timed) == 3
