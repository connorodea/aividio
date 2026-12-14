"""Offline tests for G61 (voice cloning provider lifecycle/filtering) and G63 (Replicate Whisper)."""

from __future__ import annotations

import io
import json
import math
import struct
import uuid
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from video_studio.config import Settings
from video_studio.providers.base import ProviderError
from video_studio.providers.replicate import ReplicateClient
from video_studio.providers.replicate_whisper import (
    DEFAULT_REPLICATE_WHISPER_MODEL,
    ReplicateWhisperAligner,
    parse_replicate_whisper_output,
)
from video_studio.tools.audio_ai import TranscribeTool
from video_studio.voice_cloning import (
    VoicePolicyError,
    clone_voice_on_provider,
    delete_voice_on_provider,
    list_tenant_voices,
)


def _audible_wav(path: Path, *, duration_s: float = 1.5, rate: int = 22050) -> Path:
    n = int(rate * duration_s)
    frames = bytearray()
    for i in range(n):
        sample = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / rate))
        frames.extend(struct.pack("<h", sample))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))
    path.write_bytes(buf.getvalue())
    return path


def _consent(speaker: str = "Jordan Speaker") -> dict[str, object]:
    return {
        "speaker_name": speaker,
        "attested": True,
        "confirmed": True,
        "scope": "tenant private voice cloning",
        "when": "2026-12-14T00:00:00Z",
    }


# ---------------------------------------------------------------------------
# G61: Voice cloning sample custody, consent, provider creation/deletion, filter
# ---------------------------------------------------------------------------


def test_g61_clone_voice_on_elevenlabs_and_delete(tmp_path: Path):
    sample = _audible_wav(tmp_path / "sample.wav")
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST" and request.url.path == "/v1/voices/add":
            assert request.headers["xi-api-key"] == "el-key"
            return httpx.Response(
                200,
                json={"voice_id": "el_cloned_42", "preview_url": "https://cdn.example/prev.mp3"},
            )
        if request.method == "DELETE" and request.url.path == "/v1/voices/el_cloned_42":
            assert request.headers["xi-api-key"] == "el-key"
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        created = clone_voice_on_provider(
            "elevenlabs",
            name="Jordan Studio",
            audio_samples=[sample],
            consent_attestation=_consent(),
            description="Warm narration voice",
            api_key="el-key",
            client=client,
        )
        deleted = delete_voice_on_provider("elevenlabs", created["voice_id"], api_key="el-key", client=client)

    assert created["voice_id"] == "el_cloned_42"
    assert created["remote_managed"] is True
    assert len(created["sample_sha256s"]) == 1
    assert deleted["deleted"] is True
    assert deleted["remote_deleted"] is True


def test_g61_clone_voice_local_replicate_custody_and_scrub(tmp_path: Path):
    sample = _audible_wav(tmp_path / "ref.wav")
    custody = tmp_path / "custody"

    # Finding #3: Replicate creation must fail before writing custody files when token is absent.
    with pytest.raises(ProviderError, match="VS_REPLICATE_API_TOKEN"):
        clone_voice_on_provider(
            "replicate",
            name="No Token Narrator",
            audio_samples=[sample],
            consent_attestation=_consent(),
            custody_dir=custody,
        )
    assert not custody.exists()

    created = clone_voice_on_provider(
        "replicate",
        name="Local Narrator",
        audio_samples=[sample],
        consent_attestation=_consent(),
        api_key="rep-token",
        custody_dir=custody,
    )
    assert created["remote_managed"] is False
    ref_path = Path(created["reference_audio"])
    assert ref_path.is_file()
    assert ref_path.parent.parent == custody

    deleted = delete_voice_on_provider("replicate", created["voice_id"], local_dir=ref_path.parent)
    assert deleted["deleted"] is True
    assert deleted["local_only"] is True
    assert not ref_path.exists()


def test_g61_clone_voice_enforces_consent_and_impersonation(tmp_path: Path):
    sample = _audible_wav(tmp_path / "ref.wav")

    with pytest.raises(VoicePolicyError, match="unsupported external voice cloning provider"):
        clone_voice_on_provider("local", name="Local Engine", audio_samples=[sample], consent_attestation=_consent())

    with pytest.raises(VoicePolicyError, match="consent_attestation"):
        clone_voice_on_provider(
            "replicate", name="No Consent", audio_samples=[sample], consent_attestation=None, api_key="rep-tok"
        )

    with pytest.raises(VoicePolicyError):
        clone_voice_on_provider(
            "replicate",
            name="Elon Musk",
            audio_samples=[sample],
            consent_attestation=_consent("Jordan Speaker"),
            api_key="rep-tok",
        )


def test_g61_list_tenant_voices_filters_by_provider_language_and_search():
    tid = uuid.uuid4()
    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tid,
            kind="cloned",
            name="Studio English Host",
            description="Deep documentary tone",
            language="en-us",
            model_id="openvoice-v2",
            provenance={},
        ),
        SimpleNamespace(
            id=uuid.uuid4(),
            tenant_id=tid,
            kind="designed",
            name="Spanish Explainer",
            description="Bright upbeat narrator",
            language="es",
            model_id="kokoro-design",
            provenance={"external_provider": "elevenlabs"},
        ),
    ]

    class _FakeScalars:
        def __init__(self, items):
            self._items = items

        def all(self):
            return self._items

    class _FakeDB:
        def scalars(self, _stmt):
            return _FakeScalars(rows)

    db = _FakeDB()
    assert len(list_tenant_voices(db, tid, provider="openvoice")) == 1
    assert len(list_tenant_voices(db, tid, provider="elevenlabs")) == 1
    assert len(list_tenant_voices(db, tid, language="es")) == 1
    assert len(list_tenant_voices(db, tid, language="en")) == 1
    assert len(list_tenant_voices(db, tid, search="documentary")) == 1
    assert list_tenant_voices(db, tid, search="nonexistent") == []


# ---------------------------------------------------------------------------
# G63: Replicate Whisper transcription + cost estimate + TranscribeTool
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"words": [{"word": "Hello", "start": 0.0, "end": 0.5}, {"word": "world", "start": 0.4, "end": 0.9}]},
        {
            "segments": [
                {"words": [{"word": "Hello", "start": 0.0, "end": 0.5}, {"word": "world", "start": 0.5, "end": 0.9}]}
            ]
        },
        {"chunks": [{"text": "Hello", "timestamp": [0.0, 0.5]}, {"text": "world", "timestamp": [0.5, 0.9]}]},
        json.dumps(
            {"words": [{"word": "Hello", "start": 0.0, "end": 0.5}, {"word": "world", "start": 0.5, "end": 0.9}]}
        ),
    ],
)
def test_g63_parse_replicate_whisper_output_shapes_and_monotonic_clamping(payload):
    words = parse_replicate_whisper_output(payload)
    assert [(w.text, w.start_ms, w.end_ms) for w in words] == [
        ("Hello", 0, 500),
        ("world", 500, 900),
    ]


def test_g63_replicate_whisper_aligner_and_transcribe_tool(tmp_path: Path):
    audio = _audible_wav(tmp_path / "speech.wav", duration_s=2.0)
    posts: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(json.loads(request.content))
            return httpx.Response(
                201,
                json={
                    "id": "pred-whisper-1",
                    "status": "succeeded",
                    "output": {
                        "language": "en",
                        "words": [
                            {"word": "Video", "start": 0.1, "end": 0.5},
                            {"word": "Studio", "start": 0.55, "end": 1.1},
                        ],
                    },
                },
            )
        raise AssertionError(f"Unexpected {request.method} {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        rep_client = ReplicateClient("rep-token", client=http, poll_interval_s=0.0)
        aligner = ReplicateWhisperAligner("rep-token", client=rep_client)
        words = aligner.words(audio, language="en")
        estimate = aligner.estimate_cost(2.0)

        assert [w.text for w in words] == ["Video", "Studio"]
        assert aligner.language == "en"
        assert estimate.unit == "compute_second"
        assert estimate.unit_price_usd == pytest.approx(0.000975)
        assert estimate.estimated_usd == pytest.approx(32.0 * 0.000975)
        assert estimate.provider == "replicate"

        settings = Settings(_env_file=None, replicate_api_token="rep-token")
        tool = TranscribeTool(settings=settings, http_client=http)
        out = tool.run({"audio": audio}, {"backend": "replicate", "formats": ["json", "srt"]}, tmp_path / "out")

    assert out.data["backend"] == "replicate"
    assert out.data["model"] == DEFAULT_REPLICATE_WHISPER_MODEL
    assert out.data["word_count"] == 2
    assert out.data["cost_estimate"]["estimated_usd"] is not None
    assert (tmp_path / "out" / "transcript.srt").is_file()
    assert posts[0]["input"]["timestamp"] == "word"


def test_g63_replicate_whisper_requires_token_and_existing_file(tmp_path: Path):
    with pytest.raises(ProviderError, match="not found"):
        ReplicateWhisperAligner("tok").words(tmp_path / "missing.wav")
    audio = _audible_wav(tmp_path / "ok.wav")
    with pytest.raises(ProviderError, match="VS_REPLICATE_API_TOKEN"):
        ReplicateWhisperAligner("").words(audio)


def _upload_ready_audio(client, headers, path: Path) -> str:
    data = path.read_bytes()
    r = client.post("/v1/uploads", json={"filename": path.name, "size_bytes": len(data)}, headers=headers)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    p = client.patch(
        f"/v1/uploads/{uid}",
        content=data,
        headers={**headers, "Upload-Offset": "0", "Content-Type": "application/octet-stream"},
    )
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/uploads/{uid}/complete", headers=headers)
    assert c.status_code == 200, c.text
    assert c.json()["status"] == "ready"
    return uid


def test_f11_clone_route_lifecycle_provider_create_synthesize_and_delete_cleanup(
    client, make_tenant, data_dir, monkeypatch, tmp_path: Path
):
    import uuid

    from video_studio.config import get_settings
    from video_studio.voice_cloning import list_pending_external_cleanups, voice_dir

    tenant_id, owner = make_tenant()
    base = get_settings()
    cfg = base.model_copy(update={"elevenlabs_api_key": "el-secret-key"})
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: cfg)

    pcm_bytes = struct.pack("<2400h", *([600] * 2400))
    remote_calls: list[tuple[str, str]] = []
    delete_status = {"code": 200}

    def el_handler(request: httpx.Request) -> httpx.Response:
        remote_calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/v1/voices/add":
            return httpx.Response(200, json={"voice_id": "el_remote_voice_1"})
        if request.method == "POST" and request.url.path.startswith("/v1/text-to-speech/el_remote_voice_1"):
            return httpx.Response(200, content=pcm_bytes)
        if request.method == "DELETE" and request.url.path == "/v1/voices/el_remote_voice_1":
            return httpx.Response(delete_status["code"], json={"status": "ok"})
        raise AssertionError(f"Unexpected ElevenLabs call: {request.method} {request.url}")

    real_client_cls = httpx.Client

    class _MockClient(real_client_cls):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(el_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _MockClient)

    def _clone_once(suffix: str) -> str:
        sample = _audible_wav(tmp_path / f"sample_{suffix}.wav", duration_s=3.5)
        consent_audio = _audible_wav(tmp_path / f"consent_{suffix}.wav", duration_s=2.5)
        sample_id = _upload_ready_audio(client, owner, sample)
        consent_id = _upload_ready_audio(client, owner, consent_audio)

        phrase_res = client.get(
            "/v1/voice-studio/consent-phrase",
            params={"speaker_name": "Jane Owner", "external_provider": "elevenlabs"},
            headers=owner,
        )
        assert phrase_res.status_code == 200, phrase_res.text
        phrase = phrase_res.json()
        assert "ElevenLabs" in phrase["phrase_text"]

        clone_res = client.post(
            "/v1/voice-studio/voices/clone",
            json={
                "name": f"Owner Remote {suffix}",
                "description": "My own consented voice",
                "sample_upload_id": sample_id,
                "external_provider": "elevenlabs",
                "consent_attestation": {
                    "speaker_name": "Jane Owner",
                    "rights_holder": "Jane Owner",
                    "statement": "I am Jane Owner and I consent to cloning my own voice on ElevenLabs.",
                    "is_account_holder": True,
                    "attested": True,
                    "consent_phrase_id": phrase["phrase_id"],
                    "recorded_transcript": phrase["phrase_text"],
                    "consent_recording_upload_id": consent_id,
                },
            },
            headers=owner,
        )
        assert clone_res.status_code == 201, clone_res.text
        body = clone_res.json()
        assert body["model_id"] == "elevenlabs-ivc"
        assert body["model_license"] == "Commercial API (ElevenLabs)"
        assert body["provenance"]["external_provider"] == "elevenlabs"
        assert body["provenance"]["external_voice_id"] == "el_remote_voice_1"
        return body["id"]

    # 1. Creation -> synthesize (hits remote ElevenLabs TTS) -> successful deletion (no cleanup queued).
    vid_ok = _clone_once("ok")
    synth_res = client.post(
        f"/v1/voice-studio/voices/{vid_ok}/synthesize",
        json={"text": "Hello from my remote cloned voice."},
        headers=owner,
    )
    assert synth_res.status_code == 200, synth_res.text
    assert any(m == "POST" and p == "/v1/voices/add" for m, p in remote_calls)
    assert any(m == "POST" and p.startswith("/v1/text-to-speech/el_remote_voice_1") for m, p in remote_calls)

    del_ok = client.delete(f"/v1/voice-studio/voices/{vid_ok}", headers=owner)
    assert del_ok.status_code == 204
    assert any(m == "DELETE" and p == "/v1/voices/el_remote_voice_1" for m, p in remote_calls)
    assert list_pending_external_cleanups(data_dir, uuid.UUID(tenant_id)) == []
    assert not voice_dir(data_dir, uuid.UUID(tenant_id), uuid.UUID(vid_ok)).exists()

    # 2. Remote delete failure (HTTP 500) must retain a durable cleanup task rather than discarding the failure.
    vid_fail = _clone_once("fail")
    delete_status["code"] = 500
    del_fail = client.delete(f"/v1/voice-studio/voices/{vid_fail}", headers=owner)
    assert del_fail.status_code == 204
    pending = list_pending_external_cleanups(data_dir, uuid.UUID(tenant_id))
    assert len(pending) == 1
    assert pending[0]["voice_id"] == vid_fail
    assert pending[0]["provider"] == "elevenlabs"
    assert pending[0]["external_voice_id"] == "el_remote_voice_1"


def test_f19_custom_post_preview_keeps_default_get_unchanged_and_enforces_tenant_isolation(
    client, make_tenant, data_dir
):
    import uuid

    from video_studio.voice_cloning import voice_dir

    tenant_a, owner_a = make_tenant()
    _, owner_b = make_tenant()

    created = client.post(
        "/v1/voice-studio/voices/design",
        json={"name": "Stable Preview Voice", "description": "Warm calm narrator voice for preview test"},
        headers=owner_a,
    )
    assert created.status_code == 201, created.text
    vid = created.json()["id"]

    # 1. Fetch default GET preview.
    get_before = client.get(f"/v1/voice-studio/voices/{vid}/preview", headers=owner_a)
    assert get_before.status_code == 200
    default_bytes = get_before.content
    assert len(default_bytes) > 44

    # 2. Tenant B cannot POST preview (404).
    other_post = client.post(
        f"/v1/voice-studio/voices/{vid}/preview",
        json={"text": "Cross tenant attempt"},
        headers=owner_b,
    )
    assert other_post.status_code == 404

    # 3. Owner POSTs custom preview -> returns custom WAV, leaves default GET untouched, cleans up temp file.
    post_custom = client.post(
        f"/v1/voice-studio/voices/{vid}/preview",
        json={"text": "One two three four five six seven eight nine ten custom text."},
        headers=owner_a,
    )
    assert post_custom.status_code == 200
    assert post_custom.content != default_bytes

    get_after = client.get(f"/v1/voice-studio/voices/{vid}/preview", headers=owner_a)
    assert get_after.status_code == 200
    assert get_after.content == default_bytes

    vdir = voice_dir(data_dir, uuid.UUID(tenant_a), uuid.UUID(vid))
    stray = list(vdir.glob(".preview-*.wav"))
    assert stray == []


def test_f2_f3_explicit_destination_consent_no_silent_external_send_and_strict_custody_reuse(
    client, make_tenant, data_dir, monkeypatch, tmp_path: Path
):
    """Findings #2 and #3: omitting external_provider never calls ElevenLabs; destination consent is bound;
    missing credentials or tampered custody sample bytes fail clearly instead of falling back to base speech."""
    from video_studio.config import get_settings

    _, owner = make_tenant()
    base = get_settings()
    el_server_cfg = base.model_copy(
        update={"tts_provider": "elevenlabs", "elevenlabs_api_key": "el-secret-key", "elevenlabs_voice_id": "el_def"}
    )
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: el_server_cfg)
    monkeypatch.setattr("video_studio.providers.netguard.public_addresses", lambda host, port: ["93.184.216.34"])

    external_calls: list[str] = []
    wav_bytes = _audible_wav(tmp_path / "rep_reply.wav", duration_s=1.0).read_bytes()

    def spy_handler(request: httpx.Request) -> httpx.Response:
        external_calls.append(f"{request.method} {request.url}")
        if request.url.host == "api.replicate.com":
            return httpx.Response(
                200,
                json={"id": "pred_clone", "status": "succeeded", "output": "https://replicate.delivery/cloned.wav"},
            )
        if str(request.url) == "https://replicate.delivery/cloned.wav":
            return httpx.Response(200, content=wav_bytes)
        raise AssertionError(f"Unexpected external call: {request.method} {request.url}")

    real_client_cls = httpx.Client

    class _MockClient(real_client_cls):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(spy_handler))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _MockClient)

    sample = _audible_wav(tmp_path / "sample.wav", duration_s=3.5)
    consent_audio = _audible_wav(tmp_path / "consent.wav", duration_s=2.5)
    sample_id = _upload_ready_audio(client, owner, sample)
    consent_id = _upload_ready_audio(client, owner, consent_audio)

    # 1. Local consent phrase with omitted external_provider on an ElevenLabs server makes ZERO external calls.
    local_phrase = client.get(
        "/v1/voice-studio/consent-phrase", params={"speaker_name": "Sam Owner"}, headers=owner
    ).json()
    res_local = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Local Only Voice",
            "sample_upload_id": sample_id,
            "model_id": "openvoice-v2",
            "consent_attestation": {
                "speaker_name": "Sam Owner",
                "rights_holder": "Sam Owner",
                "statement": "I authorize local workspace voice cloning.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": local_phrase["phrase_id"],
                "recorded_transcript": local_phrase["phrase_text"],
                "consent_recording_upload_id": consent_id,
            },
        },
        headers=owner,
    )
    assert res_local.status_code == 201, res_local.text
    assert external_calls == []
    assert "external_provider" not in res_local.json()["provenance"]
    assert res_local.json()["model_id"] == "openvoice-v2"

    # 2. Local consent phrase cannot be reused for external_provider="elevenlabs" (422), and local model_id is refused.
    res_mismatch_consent = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Bad Consent External",
            "sample_upload_id": sample_id,
            "external_provider": "elevenlabs",
            "consent_attestation": {
                "speaker_name": "Sam Owner",
                "rights_holder": "Sam Owner",
                "statement": "I authorize cloning.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": local_phrase["phrase_id"],
                "recorded_transcript": local_phrase["phrase_text"],
                "consent_recording_upload_id": consent_id,
            },
        },
        headers=owner,
    )
    assert res_mismatch_consent.status_code == 422
    assert external_calls == []

    el_phrase = client.get(
        "/v1/voice-studio/consent-phrase",
        params={"speaker_name": "Sam Owner", "external_provider": "elevenlabs"},
        headers=owner,
    ).json()
    res_bad_model = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Bad Model External",
            "sample_upload_id": sample_id,
            "model_id": "openvoice-v2",
            "external_provider": "elevenlabs",
            "consent_attestation": {
                "speaker_name": "Sam Owner",
                "rights_holder": "Sam Owner",
                "statement": "I authorize ElevenLabs cloning.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": el_phrase["phrase_id"],
                "recorded_transcript": el_phrase["phrase_text"],
                "consent_recording_upload_id": consent_id,
            },
        },
        headers=owner,
    )
    assert res_bad_model.status_code == 422
    assert external_calls == []

    # 3. Replicate clone creation fails (503) without VS_REPLICATE_API_TOKEN.
    rep_phrase = client.get(
        "/v1/voice-studio/consent-phrase",
        params={"speaker_name": "Sam Owner", "external_provider": "replicate"},
        headers=owner,
    ).json()
    assert "Replicate" in rep_phrase["phrase_text"]
    no_rep_cfg = base.model_copy(update={"replicate_api_token": ""})
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: no_rep_cfg)
    res_no_tok = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Rep No Token",
            "sample_upload_id": sample_id,
            "external_provider": "replicate",
            "consent_attestation": {
                "speaker_name": "Sam Owner",
                "rights_holder": "Sam Owner",
                "statement": "I authorize Replicate cloning.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": rep_phrase["phrase_id"],
                "recorded_transcript": rep_phrase["phrase_text"],
                "consent_recording_upload_id": consent_id,
            },
        },
        headers=owner,
    )
    assert res_no_tok.status_code == 503

    # 4. With token, Replicate clone succeeds and records engine/license; removing token or altering bytes fails.
    rep_cfg = base.model_copy(update={"replicate_api_token": "rep-secret"})
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: rep_cfg)
    res_rep = client.post(
        "/v1/voice-studio/voices/clone",
        json={
            "name": "Rep Voice",
            "sample_upload_id": sample_id,
            "external_provider": "replicate",
            "consent_attestation": {
                "speaker_name": "Sam Owner",
                "rights_holder": "Sam Owner",
                "statement": "I authorize Replicate cloning.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": rep_phrase["phrase_id"],
                "recorded_transcript": rep_phrase["phrase_text"],
                "consent_recording_upload_id": consent_id,
            },
        },
        headers=owner,
    )
    assert res_rep.status_code == 201, res_rep.text
    rep_body = res_rep.json()
    assert rep_body["model_id"] == "replicate-chatterbox"
    assert rep_body["model_license"] == "Commercial API (Replicate; MIT)"
    rep_vid = rep_body["id"]
    ref_audio_path = Path(rep_body["provenance"]["external_reference_audio"])
    assert ref_audio_path.is_file()

    # Removing credentials must fail clearly (503), NEVER silently substitute base speech!
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: no_rep_cfg)
    synth_no_tok = client.post(
        f"/v1/voice-studio/voices/{rep_vid}/synthesize",
        json={"text": "Should fail without token."},
        headers=owner,
    )
    assert synth_no_tok.status_code == 503

    # Restoring token but tampering with saved custody sample bytes must fail SHA-256 check (503) before any HTTP call.
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: rep_cfg)
    calls_before = len(external_calls)
    ref_audio_path.write_bytes(ref_audio_path.read_bytes() + b"\x00\x01")
    synth_tampered = client.post(
        f"/v1/voice-studio/voices/{rep_vid}/synthesize",
        json={"text": "Should fail on tampered bytes."},
        headers=owner,
    )
    assert synth_tampered.status_code == 503
    assert len(external_calls) == calls_before


def test_r3_f2_f3_clone_write_and_commit_failure_recovery_and_conflicting_destination_rejected(
    client, make_tenant, monkeypatch, tmp_path: Path
):
    """Round 3 Findings #2 & #3: reject dual external_provider + voicebox_profile_id before any engine call,
    and clean up remote clones + local files on provenance write and DB commit failures."""
    from types import SimpleNamespace

    from sqlalchemy.orm import Session

    from video_studio import voice_cloning, voicebox
    from video_studio.config import get_settings

    tenant_id, owner = make_tenant()
    cfg = get_settings().model_copy(update={"elevenlabs_api_key": "fixture"})
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: cfg)

    sample = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "sample.wav", duration_s=3.5))
    spoken = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "spoken.wav", duration_s=2.5))
    phrase = client.get(
        "/v1/voice-studio/consent-phrase",
        params={"speaker_name": "Jane Owner", "external_provider": "elevenlabs"},
        headers=owner,
    ).json()

    base_body = {
        "name": "Jane Project Voice",
        "external_provider": "elevenlabs",
        "sample_upload_id": sample,
        "consent_attestation": {
            "speaker_name": "Jane Owner",
            "rights_holder": "Jane Owner",
            "statement": "I authorize voice cloning for my project.",
            "is_account_holder": True,
            "attested": True,
            "consent_phrase_id": phrase["phrase_id"],
            "recorded_transcript": phrase["phrase_text"],
            "consent_recording_upload_id": spoken,
        },
    }

    calls: list[str] = []
    delete_behavior = {"ok": True}

    def fake_clone(*args, **kwargs):
        calls.append("clone")
        return {"provider": "elevenlabs", "voice_id": f"mockJane-{len(calls)}", "remote_managed": True}

    def fake_delete(provider, external_voice_id, **kwargs):
        calls.append(f"delete:{external_voice_id}")
        if not delete_behavior["ok"]:
            raise ProviderError("remote delete network failure", retryable=True)
        return {"deleted": True}

    def fake_synth(kind, text, path):
        calls.append(kind)
        return _audible_wav(path)

    monkeypatch.setattr(voice_cloning, "clone_voice_on_provider", fake_clone)
    monkeypatch.setattr(voice_cloning, "delete_voice_on_provider", fake_delete)
    monkeypatch.setattr(
        "video_studio.providers.elevenlabs_tts.ElevenLabsTTS.synthesize",
        lambda self, t, p: fake_synth("elevenlabs", t, p),
    )
    monkeypatch.setattr(voicebox, "check_choice", lambda *a: None)
    monkeypatch.setattr(voicebox, "get_connection", lambda *a: object())
    monkeypatch.setattr(
        voicebox,
        "tts_for_job",
        lambda *a, **k: SimpleNamespace(synthesize=lambda t, p: fake_synth("voicebox", t, p)),
    )

    # 1. Finding #3: Both external_provider and voicebox_profile_id -> 422 and zero engine calls.
    both_res = client.post(
        "/v1/voice-studio/voices/clone",
        headers=owner,
        json={**base_body, "voicebox_profile_id": "myprofile"},
    )
    assert both_res.status_code == 422
    assert calls == []

    # 2. Finding #2a: Provenance write OSError -> remote voice deleted and local files scrubbed.
    orig_write_text = Path.write_text

    def fail_provenance(self, *args, **kwargs):
        if self.name == "provenance.json":
            raise OSError("mock provenance write failed")
        return orig_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_provenance)
    with pytest.raises(OSError, match="mock provenance write failed"):
        client.post("/v1/voice-studio/voices/clone", headers=owner, json=base_body)
    assert "clone" in calls
    assert any(c.startswith("delete:mockJane-") for c in calls)
    assert client.get("/v1/voice-studio/voices", headers=owner).json() == []

    # 3. Finding #2b: Provenance write OSError when remote delete ALSO fails -> pending cleanup recorded.
    calls.clear()
    delete_behavior["ok"] = False
    with pytest.raises(OSError, match="mock provenance write failed"):
        client.post("/v1/voice-studio/voices/clone", headers=owner, json=base_body)
    pending = voice_cloning.list_pending_external_cleanups(cfg.data_dir, tenant_id)
    assert len(pending) == 1
    assert pending[0]["provider"] == "elevenlabs"
    assert pending[0]["external_voice_id"].startswith("mockJane-")

    # 4. Finding #2c: DB commit failure -> rollback, remote delete called, no DB row left behind.
    monkeypatch.setattr(Path, "write_text", orig_write_text)
    calls.clear()
    delete_behavior["ok"] = True
    orig_commit = Session.commit
    fail_once = {"armed": True}

    def fail_commit(self):
        if fail_once["armed"] and any(getattr(obj, "__tablename__", "") == "custom_voices" for obj in self.new):
            fail_once["armed"] = False
            raise RuntimeError("mock db commit failed")
        return orig_commit(self)

    monkeypatch.setattr(Session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="mock db commit failed"):
        client.post("/v1/voice-studio/voices/clone", headers=owner, json=base_body)
    assert "clone" in calls
    assert any(c.startswith("delete:mockJane-") for c in calls)
    assert client.get("/v1/voice-studio/voices", headers=owner).json() == []


def test_r3_f4_owner_clone_job_runs_without_shared_elevenlabs_default_voice(
    client, make_tenant, monkeypatch, tmp_path: Path
):
    """Round 3 Finding #4: an owner can run a job with their custom ElevenLabs clone even when
    VS_TTS_PROVIDER=elevenlabs and no shared VS_ELEVENLABS_VOICE_ID default is configured."""
    import uuid

    from video_studio import voice_cloning
    from video_studio.config import get_settings
    from video_studio.jobs import _job_providers

    tenant_id, owner = make_tenant()
    cfg = get_settings().model_copy(
        update={
            "pipeline": "legacy",
            "tts_provider": "elevenlabs",
            "elevenlabs_api_key": "fixture",
            "elevenlabs_voice_id": "",
        }
    )
    monkeypatch.setattr("video_studio.voice_cloning_api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.api.get_settings", lambda: cfg)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)

    sample = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "sample.wav", duration_s=3.5))
    spoken = _upload_ready_audio(client, owner, _audible_wav(tmp_path / "spoken.wav", duration_s=2.5))
    phrase = client.get(
        "/v1/voice-studio/consent-phrase",
        params={"speaker_name": "Jane Owner", "external_provider": "elevenlabs"},
        headers=owner,
    ).json()

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        voice_cloning,
        "clone_voice_on_provider",
        lambda *a, **k: {"provider": "elevenlabs", "voice_id": "mockJaneVoice", "remote_managed": True},
    )
    monkeypatch.setattr(
        "video_studio.providers.elevenlabs_tts.ElevenLabsTTS.synthesize",
        lambda self, text, path: (calls.append((self.voice, text)), _audible_wav(path))[1],
    )

    row = client.post(
        "/v1/voice-studio/voices/clone",
        headers=owner,
        json={
            "name": "Jane Project Voice",
            "external_provider": "elevenlabs",
            "sample_upload_id": sample,
            "consent_attestation": {
                "speaker_name": "Jane Owner",
                "rights_holder": "Jane Owner",
                "statement": "I authorize voice cloning for my project.",
                "is_account_holder": True,
                "attested": True,
                "consent_phrase_id": phrase["phrase_id"],
                "recorded_transcript": phrase["phrase_text"],
                "consent_recording_upload_id": spoken,
            },
        },
    )
    assert row.status_code == 201, row.text
    vid = f"custom:{row.json()['id']}"

    payload = {"voice": vid, "topic": "Spring flowers and water"}
    job = client.post("/v1/jobs", headers=owner, json=payload)
    assert job.status_code == 202, job.text

    providers = _job_providers(cfg, None, uuid.UUID(tenant_id), payload)
    out_wav = providers.tts.synthesize("These plants need water.", tmp_path / "check.wav")
    assert out_wav.is_file()
    assert calls[-1] == ("mockJaneVoice", "These plants need water.")
