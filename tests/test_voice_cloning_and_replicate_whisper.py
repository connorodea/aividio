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

    created = clone_voice_on_provider(
        "replicate",
        name="Local Narrator",
        audio_samples=[sample],
        consent_attestation=_consent(),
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

    with pytest.raises(VoicePolicyError, match="consent_attestation"):
        clone_voice_on_provider("local", name="No Consent", audio_samples=[sample], consent_attestation=None)

    with pytest.raises(VoicePolicyError):
        clone_voice_on_provider(
            "local",
            name="Elon Musk",
            audio_samples=[sample],
            consent_attestation=_consent("Jordan Speaker"),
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
        assert estimate.estimated_usd == pytest.approx(0.001)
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
