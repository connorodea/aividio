"""Unit, API, GraphQL, tenant-isolation, and real ffprobe-verified MP4 tests for VS-10-006
(Voice cloning, voice design, and voice changer — F-45, F-46, F-47).
"""

from __future__ import annotations

import base64
import json
import math
import shutil
import struct
import uuid
import wave
from pathlib import Path

import pytest

from video_studio import jobs, voice_cloning
from video_studio.audio import SAMPLE_RATE
from video_studio.config import get_settings
from video_studio.proc import run_bounded
from video_studio.render import _ffmpeg, probe
from video_studio.storage import job_dir
from video_studio.voice_cloning import (
    BLOCKED_NON_COMMERCIAL_MODELS,
    COMMERCIAL_MODELS,
    CUSTOM_PREFIX,
    VoiceCloneConsentAttestation,
    VoicePolicyError,
)


def _make_wav_bytes(*, duration_s: float = 2.0, freq_hz: float = 220.0, amplitude: float = 0.4) -> bytes:
    """Create a real 22.05kHz mono 16-bit PCM WAV byte payload (audible tone or silence when amplitude=0)."""
    import io

    n = int(SAMPLE_RATE * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        frames = bytearray()
        for i in range(n):
            t = i / SAMPLE_RATE
            val = int(max(-32767, min(32767, amplitude * 32767 * math.sin(2.0 * math.pi * freq_hz * t))))
            frames.extend(struct.pack("<h", val))
        w.writeframes(bytes(frames))
    return buf.getvalue()


def _make_mp4_bytes(tmp_path: Path, *, duration_s: float = 2.0) -> bytes:
    """Create a real playable 1080x1920 H.264 + AAC MP4 with an audible tone."""
    out = tmp_path / f"sample-{uuid.uuid4().hex[:8]}.mp4"
    proc = run_bounded(
        [
            _ffmpeg(),
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=0x1e293b:s=360x640:r=30:d={duration_s}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=240:sample_rate={SAMPLE_RATE}:duration={duration_s}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(out),
        ],
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return out.read_bytes()


def _upload_file(client, auth: dict[str, str], filename: str, payload: bytes) -> str:
    r = client.post("/v1/uploads", json={"filename": filename, "size_bytes": len(payload)}, headers=auth)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    p = client.patch(
        f"/v1/uploads/{uid}",
        content=payload,
        headers={**auth, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
    )
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/uploads/{uid}/complete", headers=auth)
    assert c.status_code == 200, c.text
    assert c.json()["status"] == "ready"
    return uid


def _ffprobe_tags(path: Path) -> dict[str, str]:
    ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
    proc = run_bounded(
        [ffprobe_bin, "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    data = json.loads(proc.stdout.decode("utf-8"))
    raw = (data.get("format") or {}).get("tags") or {}
    return {str(k).lower(): str(v) for k, v in raw.items()}


# ===========================================================================
# Unit tests (no DB required) — positive & negative
# ===========================================================================


def test_commercial_model_registry_permits_only_commercial_licenses():
    assert COMMERCIAL_MODELS
    for model in COMMERCIAL_MODELS.values():
        assert model.commercial_use is True
        assert model.license in ("MIT", "Apache-2.0")

    assert voice_cloning.resolve_model("openvoice-v2", "clone").license == "MIT"
    assert voice_cloning.resolve_model("qwen3-tts-clone", "clone").license == "Apache-2.0"
    assert voice_cloning.resolve_model("kokoro-design", "design").license == "Apache-2.0"
    assert voice_cloning.resolve_model("openvoice-v2", "change").license == "MIT"

    for blocked in ("xtts-v2", "coqui-xtts", "fish-speech-cc-by-nc", "rvc-noncommercial"):
        assert blocked in BLOCKED_NON_COMMERCIAL_MODELS
        with pytest.raises(VoicePolicyError, match="prohibits commercial use"):
            voice_cloning.resolve_model(blocked, "clone")

    with pytest.raises(VoicePolicyError, match="does not support design"):
        voice_cloning.resolve_model("openvoice-v2", "design")

    with pytest.raises(VoicePolicyError, match="unknown model"):
        voice_cloning.resolve_model("mystery-tts-99", "clone")


def test_consent_phrase_challenge_and_verification_positive_and_negative():
    tid_a = uuid.uuid4()
    tid_b = uuid.uuid4()
    secret = "test-secret"
    challenge = voice_cloning.build_consent_phrase(secret, tid_a, "Alex Rivera")
    assert challenge["phrase_id"].startswith("vc-consent-")
    assert "Alex Rivera" in challenge["phrase_text"]

    # Positive: matching recorded transcript
    verified = voice_cloning.verify_consent_phrase_match(
        signing_secret=secret,
        tenant_id=tid_a,
        speaker_name="Alex Rivera",
        phrase_id=challenge["phrase_id"],
        recorded_transcript=challenge["phrase_text"],
    )
    assert verified["match_ratio"] == 1.0

    # Negative: wrong tenant's phrase_id
    with pytest.raises(VoicePolicyError, match="does not match this account"):
        voice_cloning.verify_consent_phrase_match(
            signing_secret=secret,
            tenant_id=tid_b,
            speaker_name="Alex Rivera",
            phrase_id=challenge["phrase_id"],
            recorded_transcript=challenge["phrase_text"],
        )

    # Negative: wrong recorded transcript
    with pytest.raises(VoicePolicyError, match="does not match the required account-holder consent phrase"):
        voice_cloning.verify_consent_phrase_match(
            signing_secret=secret,
            tenant_id=tid_a,
            speaker_name="Alex Rivera",
            phrase_id=challenge["phrase_id"],
            recorded_transcript="The quick brown fox jumps over the lazy dog in the park.",
        )

    # Negative: malformed phrase_id
    with pytest.raises(VoicePolicyError, match="invalid consent_phrase_id"):
        voice_cloning.verify_consent_phrase_match(
            signing_secret=secret,
            tenant_id=tid_a,
            speaker_name="Alex Rivera",
            phrase_id="not-a-valid-phrase",
            recorded_transcript=challenge["phrase_text"],
        )


def test_consent_attestation_enforces_account_holder_self_only():
    # Positive
    att = VoiceCloneConsentAttestation(
        attested=True,
        is_account_holder=True,
        speaker_name="Alex Rivera",
        rights_holder="Alex Rivera",
        statement="I am the account holder and authorize cloning my voice.",
        consent_phrase_id="vc-consent-0123456789abcdef",
        consent_recording_upload_id=uuid.uuid4(),
        recorded_transcript="I, Alex Rivera, am the account holder and I authorize Video Studio to clone my voice.",
    )
    assert att.is_account_holder is True

    # Negative: someone else's voice (is_account_holder=False)
    with pytest.raises(ValueError, match="only the account holder's own voice"):
        VoiceCloneConsentAttestation(
            attested=True,
            is_account_holder=False,
            speaker_name="Jordan Lee",
            rights_holder="Alex Rivera",
            statement="Cloning my coworker's voice.",
            consent_phrase_id="vc-consent-0123456789abcdef",
            consent_recording_upload_id=uuid.uuid4(),
            recorded_transcript="I, Jordan Lee, authorize cloning my voice for this workspace.",
        )

    # Negative: attested=False
    with pytest.raises(ValueError, match="attested must be true"):
        VoiceCloneConsentAttestation(
            attested=False,
            is_account_holder=True,
            speaker_name="Alex Rivera",
            rights_holder="Alex Rivera",
            statement="Not attested yet.",
            consent_phrase_id="vc-consent-0123456789abcdef",
            consent_recording_upload_id=uuid.uuid4(),
            recorded_transcript="I, Alex Rivera, am the account holder and I authorize Video Studio to clone my voice.",
        )


def test_anti_impersonation_blocks_public_figures_and_mimicry():
    # Positive: ordinary names and generic vocal descriptions pass
    voice_cloning.check_no_impersonation("Alex Rivera", field="speaker_name")
    voice_cloning.check_no_impersonation(
        "Warm calm British female documentary narrator in her thirties with steady pace",
        field="description",
    )

    # Negative: public figures blocked
    for name in ("Morgan Freeman", "Taylor Swift", "Donald Trump", "David Attenborough", "Elon Musk"):
        with pytest.raises(VoicePolicyError, match="impersonation of public figures"):
            voice_cloning.check_no_impersonation(f"Voice of {name}", field="description")

    # Negative: impersonation directives blocked
    for prompt in (
        "Impersonate my boss on this call",
        "Make it sound like a famous actor",
        "Deepfake voice for ads",
    ):
        with pytest.raises(VoicePolicyError, match="impersonation"):
            voice_cloning.check_no_impersonation(prompt, field="description")


def test_design_spec_derivation_and_audio_inspection(tmp_path: Path):
    spec = voice_cloning.derive_design_spec("Warm calm British female documentary narrator with slow steady delivery")
    assert spec["gender"] == "female"
    assert spec["accent"] == "british"
    assert spec["language"] == "en-gb"
    assert spec["pace"] < 1.0
    assert spec["warmth"] > 0.6

    # Positive audio inspection
    good_wav = tmp_path / "good.wav"
    good_wav.write_bytes(_make_wav_bytes(duration_s=2.0, freq_hz=260.0, amplitude=0.4))
    info = voice_cloning.inspect_audio_upload(good_wav, label="consent recording", min_ms=1000, max_ms=60000)
    assert info["duration_ms"] >= 1900
    assert info["rms_dbfs"] > -20.0

    # Negative: silent audio rejected
    silent_wav = tmp_path / "silent.wav"
    silent_wav.write_bytes(_make_wav_bytes(duration_s=2.0, amplitude=0.0))
    with pytest.raises(VoicePolicyError, match="silent"):
        voice_cloning.inspect_audio_upload(silent_wav, label="consent recording", min_ms=1000, max_ms=60000)

    # Negative: too short audio rejected
    short_wav = tmp_path / "short.wav"
    short_wav.write_bytes(_make_wav_bytes(duration_s=0.3, amplitude=0.4))
    with pytest.raises(VoicePolicyError, match="too short"):
        voice_cloning.inspect_audio_upload(short_wav, label="consent recording", min_ms=1000, max_ms=60000)


def test_shape_and_watermark_embeds_container_metadata(tmp_path: Path):
    src = tmp_path / "src.wav"
    out = tmp_path / "out.wav"
    src.write_bytes(_make_wav_bytes(duration_s=1.5, freq_hz=240.0, amplitude=0.35))
    model = COMMERCIAL_MODELS["kokoro-design"]
    wm_id = voice_cloning.watermark_id_for(uuid.uuid4(), uuid.uuid4(), "designed")
    voice_cloning.shape_and_watermark_wav(
        src,
        out,
        voice_id="custom:11111111-1111-4111-8111-111111111111",
        model=model,
        watermark_id=wm_id,
        disclosure=voice_cloning.AI_DISCLOSURE_DESIGNED,
        c2pa_action="c2pa.synthesized",
        provenance_sha256="a" * 64,
        pitch_semitones=1.5,
        pace=1.0,
        warmth=0.7,
    )
    assert out.is_file() and out.stat().st_size > 1000
    tags = _ffprobe_tags(out)
    assert wm_id in tags.get("comment", "") or tags.get("ai_watermark_id") == wm_id


# ===========================================================================
# Full API + DB + Tenant Isolation + Real Playable MP4 Integration Tests
# ===========================================================================


@pytest.mark.db
def test_voice_cloning_design_changer_isolation_deletion_and_mp4(client, make_tenant, data_dir, tmp_path, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda job_id: None)
    tenant_a, auth_a = make_tenant(f"vc-a-{uuid.uuid4().hex[:8]}")
    _, auth_b = make_tenant(f"vc-b-{uuid.uuid4().hex[:8]}")

    # 1. Commercial models catalog
    r = client.get("/v1/voice-studio/models", headers=auth_a)
    assert r.status_code == 200, r.text
    models_data = r.json()
    assert all(m["commercial_use"] is True for m in models_data["models"])
    assert "xtts-v2" in models_data["blocked_non_commercial_models"]

    # 2. Fetch account-holder consent phrase
    cp = client.get("/v1/voice-studio/consent-phrase", params={"speaker_name": "Alex Rivera"}, headers=auth_a)
    assert cp.status_code == 200, cp.text
    phrase = cp.json()
    assert phrase["phrase_id"].startswith("vc-consent-")

    # Negative: public figure rejected on consent-phrase
    bad_cp = client.get("/v1/voice-studio/consent-phrase", params={"speaker_name": "Morgan Freeman"}, headers=auth_a)
    assert bad_cp.status_code == 422

    # 3. Upload sample audio, spoken consent audio, and a silent audio clip
    sample_upload_id = _upload_file(client, auth_a, "voice_sample.wav", _make_wav_bytes(duration_s=2.5, freq_hz=210.0))
    consent_upload_id = _upload_file(
        client, auth_a, "consent_phrase.wav", _make_wav_bytes(duration_s=2.2, freq_hz=240.0)
    )
    silent_upload_id = _upload_file(client, auth_a, "silent.wav", _make_wav_bytes(duration_s=2.0, amplitude=0.0))
    tenant_b_upload_id = _upload_file(
        client, auth_b, "other_tenant.wav", _make_wav_bytes(duration_s=2.0, freq_hz=220.0)
    )

    valid_consent = {
        "attested": True,
        "is_account_holder": True,
        "speaker_name": "Alex Rivera",
        "rights_holder": "Alex Rivera",
        "statement": "I am the account holder and authorize cloning my own voice.",
        "scope": "self-voice-cloning",
        "consent_phrase_id": phrase["phrase_id"],
        "consent_recording_upload_id": consent_upload_id,
        "recorded_transcript": phrase["phrase_text"],
    }

    # --- Negative cloning checks (server-side enforcement) ---
    # 3a. Non-account-holder rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Friend Voice",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": {**valid_consent, "is_account_holder": False},
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3b. Unattested rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Unattested",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": {**valid_consent, "attested": False},
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3c. Mismatched consent transcript rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Wrong Transcript",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": {
                **valid_consent,
                "recorded_transcript": "This is completely unrelated speech that does not grant permission.",
            },
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3d. Silent consent recording rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Silent Consent",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": {**valid_consent, "consent_recording_upload_id": silent_upload_id},
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3e. Reusing sample upload as consent recording rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Same Upload",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": {**valid_consent, "consent_recording_upload_id": sample_upload_id},
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3f. Non-commercial model rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Bad License",
            "model_id": "xtts-v2",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": valid_consent,
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3g. Public-figure impersonation rejected (422)
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Morgan Freeman Clone",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": valid_consent,
        },
        headers=auth_a,
    )
    assert r.status_code == 422

    # 3h. Cross-tenant upload IDs rejected with 404!
    r = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Stolen Sample",
            "sample_upload_id": tenant_b_upload_id,
            "consent_attestation": valid_consent,
        },
        headers=auth_a,
    )
    assert r.status_code == 404

    # 4. Positive: clone account holder's voice (201)
    cloned_resp = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Alex Studio Voice",
            "description": "Account holder narration voice",
            "model_id": "openvoice-v2",
            "sample_upload_id": sample_upload_id,
            "consent_attestation": valid_consent,
        },
        headers=auth_a,
    )
    assert cloned_resp.status_code == 201, cloned_resp.text
    cloned = cloned_resp.json()
    cloned_id = cloned["id"]
    cloned_voice_id = cloned["voice_id"]
    assert cloned_voice_id == f"{CUSTOM_PREFIX}{cloned_id}"
    assert cloned["kind"] == "cloned"
    assert cloned["commercial_use_permitted"] is True
    assert cloned["model_license"] == "MIT"
    assert cloned["tenant_private"] is True
    assert cloned["watermark_id"].startswith("wm_")
    assert cloned["consent_attestation_sha256"]
    assert cloned["provenance"]["ai_generated"] is True

    # 5. Positive: voice design from text description (201)
    design_resp = client.post(
        "/v1/voice-studio/voices/design",
        json={
            "name": "Calm Documentary",
            "description": "Warm calm British female documentary narrator in her thirties with steady pace",
            "model_id": "kokoro-design",
        },
        headers=auth_a,
    )
    assert design_resp.status_code == 201, design_resp.text
    designed = design_resp.json()
    designed_id = designed["id"]
    assert designed["kind"] == "designed"
    assert designed["model_license"] == "Apache-2.0"
    assert designed["design_spec"]["gender"] == "female"
    assert designed["design_spec"]["accent"] == "british"

    # Negative: voice design impersonation rejected (422)
    bad_design = client.post(
        "/v1/voice-studio/voices/design",
        json={
            "name": "Celeb Narrator",
            "description": "Sound like David Attenborough narrating wildlife documentaries",
        },
        headers=auth_a,
    )
    assert bad_design.status_code == 422

    # 6. GET /v1/voices includes tenant A's custom voices, NOT visible to tenant B
    voices_a = client.get("/v1/voices", headers=auth_a)
    assert voices_a.status_code == 200
    ids_a = {v["id"] for v in voices_a.json()}
    assert cloned_voice_id in ids_a
    assert designed["voice_id"] in ids_a

    voices_b = client.get("/v1/voices", headers=auth_b)
    assert voices_b.status_code == 200
    ids_b = {v["id"] for v in voices_b.json()}
    assert cloned_voice_id not in ids_b
    assert designed["voice_id"] not in ids_b

    # 7. Preview & synthesize & patch for tenant A
    prev_a = client.get(f"/v1/voice-studio/voices/{cloned_id}/preview", headers=auth_a)
    assert prev_a.status_code == 200
    assert prev_a.content[:4] == b"RIFF"

    prev_via_voices = client.get(f"/v1/voices/{cloned_voice_id}/preview", headers=auth_a)
    assert prev_via_voices.status_code == 200
    assert prev_via_voices.content[:4] == b"RIFF"

    synth_a = client.post(
        f"/v1/voice-studio/voices/{designed_id}/synthesize",
        json={"text": "Ocean currents carry heat across the globe.", "speed": 1.0},
        headers=auth_a,
    )
    assert synth_a.status_code == 200, synth_a.text
    synth_data = synth_a.json()
    assert synth_data["ai_generated"] is True
    assert synth_data["duration_ms"] > 500
    assert base64.b64decode(synth_data["audio_base64"])[:4] == b"RIFF"

    patch_a = client.patch(
        f"/v1/voice-studio/voices/{designed_id}",
        json={"name": "Calm Doc v2", "warmth": 0.8},
        headers=auth_a,
    )
    assert patch_a.status_code == 200
    assert patch_a.json()["name"] == "Calm Doc v2"

    # 8. Voice changer (F-47) on uploaded audio AND uploaded video
    mp4_upload_id = _upload_file(client, auth_a, "clip.mp4", _make_mp4_bytes(tmp_path, duration_s=2.0))
    change_consent = {
        "attested": True,
        "speaker_name": "Alex Rivera",
        "rights_holder": "Alex Rivera",
        "statement": "I hold full voice rights and consent to convert this recording.",
        "scope": "voice-changer",
    }

    # Negative: missing consent (422)
    bad_ch = client.post(
        "/v1/voice-studio/change",
        json={"source_upload_id": sample_upload_id, "target_voice_id": cloned_voice_id},
        headers=auth_a,
    )
    assert bad_ch.status_code == 422

    # Positive: audio voice change -> WAV
    ch_audio = client.post(
        "/v1/voice-studio/change",
        json={
            "source_upload_id": sample_upload_id,
            "target_voice_id": cloned_voice_id,
            "consent_attestation": change_consent,
        },
        headers=auth_a,
    )
    assert ch_audio.status_code == 201, ch_audio.text
    ch_audio_data = ch_audio.json()
    assert ch_audio_data["output_format"] == "wav"
    assert ch_audio_data["duration_ms"] > 1000
    dl_wav = client.get(f"/v1/voice-studio/changes/{ch_audio_data['id']}/output", headers=auth_a)
    assert dl_wav.status_code == 200 and dl_wav.content[:4] == b"RIFF"

    # Positive: video voice change -> MP4 with H.264 + AAC + AI disclosure tags
    ch_vid = client.post(
        "/v1/voice-studio/change",
        json={
            "source_upload_id": mp4_upload_id,
            "target_voice_id": designed["voice_id"],
            "consent_attestation": change_consent,
        },
        headers=auth_a,
    )
    assert ch_vid.status_code == 201, ch_vid.text
    ch_vid_data = ch_vid.json()
    assert ch_vid_data["output_format"] == "mp4"
    dl_mp4 = client.get(f"/v1/voice-studio/changes/{ch_vid_data['id']}/output", headers=auth_a)
    assert dl_mp4.status_code == 200
    changed_mp4 = tmp_path / "changed_out.mp4"
    changed_mp4.write_bytes(dl_mp4.content)
    vc_probe = probe(changed_mp4)
    v_streams = [s for s in vc_probe["streams"] if s["codec_type"] == "video"]
    a_streams = [s for s in vc_probe["streams"] if s["codec_type"] == "audio"]
    assert v_streams and v_streams[0]["codec_name"] == "h264"
    assert a_streams and a_streams[0]["codec_name"] == "aac"
    vc_tags = _ffprobe_tags(changed_mp4)
    assert vc_tags.get("ai_generated") == "true"
    assert (
        ch_vid_data["watermark_id"] in vc_tags.get("comment", "")
        or vc_tags.get("ai_watermark_id") == ch_vid_data["watermark_id"]
    )

    # 9. STRICT TENANT ISOLATION: Tenant B gets 404 (never 403) on every Tenant A resource!
    for resp in (
        client.get(f"/v1/voice-studio/voices/{cloned_id}", headers=auth_b),
        client.patch(f"/v1/voice-studio/voices/{cloned_id}", json={"name": "Hijack"}, headers=auth_b),
        client.delete(f"/v1/voice-studio/voices/{cloned_id}", headers=auth_b),
        client.get(f"/v1/voice-studio/voices/{cloned_id}/preview", headers=auth_b),
        client.get(f"/v1/voices/{cloned_voice_id}/preview", headers=auth_b),
        client.post(f"/v1/voice-studio/voices/{cloned_id}/synthesize", json={"text": "Steal"}, headers=auth_b),
        client.post("/v1/jobs", json={"topic": "Stolen voice job", "voice": cloned_voice_id}, headers=auth_b),
        client.post(
            "/v1/voice-studio/change",
            json={
                "source_upload_id": tenant_b_upload_id,
                "target_voice_id": cloned_voice_id,
                "consent_attestation": change_consent,
            },
            headers=auth_b,
        ),
        client.get(f"/v1/voice-studio/changes/{ch_audio_data['id']}", headers=auth_b),
        client.get(f"/v1/voice-studio/changes/{ch_audio_data['id']}/output", headers=auth_b),
        client.delete(f"/v1/voice-studio/changes/{ch_audio_data['id']}", headers=auth_b),
    ):
        assert resp.status_code == 404, f"expected 404 for cross-tenant access, got {resp.status_code}: {resp.text}"

    assert client.get("/v1/voice-studio/voices", headers=auth_b).json() == []
    assert client.get("/v1/voice-studio/changes", headers=auth_b).json() == []

    # 10. REAL PLAYABLE 1080x1920 MP4 END-TO-END RENDER using tenant A's cloned voice!
    job_resp = client.post(
        "/v1/jobs",
        json={
            "topic": "Ocean Tides Explained",
            "script": "Ocean tides rise and fall with the moon's gravity. Every shoreline follows this rhythm.",
            "voice": cloned_voice_id,
            "visuals": "stock",
            "effects": False,
        },
        headers=auth_a,
    )
    assert job_resp.status_code == 202, job_resp.text
    job_id = job_resp.json()["id"]
    jobs.execute(uuid.UUID(job_id), get_settings(), None, final_attempt=True)

    done = client.get(f"/v1/jobs/{job_id}", headers=auth_a).json()
    assert done["status"] == "succeeded", done

    jdir = job_dir(data_dir, uuid.UUID(tenant_a), uuid.UUID(job_id))
    mp4_path = jdir / "output.mp4"
    srt_path = jdir / "captions.srt"
    tl_path = jdir / "timeline.json"
    assert mp4_path.is_file() and mp4_path.stat().st_size > 10_000
    assert srt_path.is_file() and "Ocean tides" in srt_path.read_text(encoding="utf-8")

    tl = json.loads(tl_path.read_text(encoding="utf-8"))
    narr_assets = [a for a in tl["assets"] if a["kind"] == "audio" and a["id"] == "narration"]
    assert narr_assets
    narr_prov = narr_assets[0]["provenance"]
    assert narr_prov["voice"] == cloned_voice_id
    assert narr_prov["ai_generated"] is True
    assert narr_prov["watermark_id"] == cloned["watermark_id"]
    assert narr_prov["license"] == "MIT"

    info = probe(mp4_path)
    vs = [s for s in info["streams"] if s["codec_type"] == "video"]
    aus = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert vs and vs[0]["width"] == 1080 and vs[0]["height"] == 1920 and vs[0]["codec_name"] == "h264"
    assert aus and aus[0]["codec_name"] == "aac"
    mp4_dur_ms = int(round(float(info["format"]["duration"]) * 1000))
    assert abs(mp4_dur_ms - tl["duration_ms"]) <= 150, f"mp4={mp4_dur_ms}ms vs timeline={tl['duration_ms']}ms"
    mp4_tags = _ffprobe_tags(mp4_path)
    assert mp4_tags.get("ai_generated") == "true"
    assert mp4_tags.get("ai_watermark_id") == cloned["watermark_id"]

    # 11. GraphQL parity check against live DB
    gql_resp = client.post(
        "/v1/graphql",
        json={
            "query": (
                "{ voiceStudioModels { models { id license commercialUse } } "
                "customVoices { voiceId kind modelLicense tenantPrivate } }"
            )
        },
        headers=auth_a,
    )
    assert gql_resp.status_code == 200, gql_resp.text
    gql_body = gql_resp.json()
    assert "errors" not in gql_body, gql_body
    assert len(gql_body["data"]["customVoices"]) == 2
    assert any(v["voiceId"] == cloned_voice_id for v in gql_body["data"]["customVoices"])

    # 12. Permanent deletion scrubs DB row AND on-disk files; subsequent access gets 404
    vdir_on_disk = voice_cloning.voice_dir(get_settings().data_dir, uuid.UUID(tenant_a), uuid.UUID(cloned_id))
    assert vdir_on_disk.is_dir()
    del_resp = client.delete(f"/v1/voice-studio/voices/{cloned_id}", headers=auth_a)
    assert del_resp.status_code == 204
    assert not vdir_on_disk.exists()
    assert client.get(f"/v1/voice-studio/voices/{cloned_id}", headers=auth_a).status_code == 404
    assert client.get(f"/v1/voices/{cloned_voice_id}/preview", headers=auth_a).status_code == 404
    assert (
        client.post("/v1/jobs", json={"topic": "After delete", "voice": cloned_voice_id}, headers=auth_a).status_code
        == 404
    )

    # Delete voice change run too
    del_ch = client.delete(f"/v1/voice-studio/changes/{ch_audio_data['id']}", headers=auth_a)
    assert del_ch.status_code == 204
    assert client.get(f"/v1/voice-studio/changes/{ch_audio_data['id']}", headers=auth_a).status_code == 404
