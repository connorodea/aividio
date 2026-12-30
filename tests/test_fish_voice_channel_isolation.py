"""Regression tests for Fish Audio voice references, channel voice inheritance, and tenant voice isolation."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from video_studio import api, voices
from video_studio.channels import ChannelConfig
from video_studio.config import Settings
from video_studio.providers.base import ProviderError


def test_fish_dashboard_can_select_listed_references():
    node = shutil.which("node")
    if node is None:
        pytest.skip("dashboard requires Node")
    module = (Path(__file__).resolve().parents[1] / "web/lib/voices.ts").as_uri()
    script = f"""
import assert from 'node:assert/strict';
import {{parseVoices, VOICE_ID}} from {module!r};
const voice = {{id: 'fish:public-ref', provider: 'fish_audio', name: 'Harbor'}};
assert.equal(parseVoices([voice])[0]?.provider, 'fish_audio');
assert.equal(VOICE_ID.test(voice.id), true);
assert.equal(VOICE_ID.test('fish:../invalid'), false);
"""
    subprocess.run([node, "--experimental-strip-types", "--input-type=module", "-e", script], check=True)


def test_fish_admission_refuses_foreign_reference(monkeypatch):
    from fastapi import HTTPException

    owner, other = uuid.uuid4(), uuid.uuid4()
    settings = Settings(tts_provider="fish_audio", fish_audio_tenant_voices={owner: {"my-voice": "Mine"}})
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    with pytest.raises(HTTPException) as exc:
        api._check_voice(None, other, "fish:my-voice")
    assert exc.value.status_code == 422
    api._check_voice(None, owner, "fish:my-voice")


def test_explicit_fish_uses_public_and_only_this_tenants_voices():
    from video_studio.agentic_director.providers import VoicePolicyError, VoicePolicyValidator
    from video_studio.providers.fish_audio_tts import approved_fish_voice

    owner, other = uuid.uuid4(), uuid.uuid4()
    cfg = Settings(
        tts_provider="espeak",
        fish_audio_public_voices={"harbor": "Harbor"},
        fish_audio_tenant_voices={owner: {"mine": "Mine"}},
    )
    for tenant in (owner, other):
        assert approved_fish_voice(cfg, "fish:harbor", tenant) == "harbor"
    assert approved_fish_voice(cfg, "mine", owner) == "mine"
    with pytest.raises(ProviderError, match="approved"):
        approved_fish_voice(cfg, "mine", other)
    with pytest.raises(VoicePolicyError):
        VoicePolicyValidator("deepgram", "harbor", approved_fish_voices=cfg.fish_audio_public_voices)


def test_explicit_fish_director_admission_with_other_default(client, make_tenant, monkeypatch):
    owner, _ = make_tenant()
    _, headers = make_tenant()
    cfg = Settings(
        tts_provider="espeak",
        fish_audio_public_voices={"harbor": "Harbor"},
        fish_audio_tenant_voices={owner: {"mine": "Mine"}},
    )
    monkeypatch.setattr("video_studio.director_api.get_settings", lambda: cfg)
    body = {
        "brief": "Ocean habitats",
        "duration_s": 8,
        "budget_usd": 0.5,
        "offline_fixture": True,
        "voice_model": "fish:s2-pro",
    }
    for voice, status in (("mine", 422), ("harbor", 201)):
        result = client.post("/v1/director/runs", headers=headers, json={**body, "voice_id": voice})
        assert result.status_code == status, result.text


def test_fish_job_admission_uses_only_published_or_owned_voices(client, make_tenant, monkeypatch):
    owner_id, owner = make_tenant()
    _, other = make_tenant()
    settings = Settings(
        tts_provider="fish_audio",
        fish_audio_voice="server",
        fish_audio_public_voices={"harbor": "Harbor"},
        fish_audio_tenant_voices={owner_id: {"private-ref": "Personal narrator"}},
    )
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)

    def submit(headers, voice):
        return client.post(
            "/v1/jobs", headers=headers, json={"topic": "Ocean habitats", "voice": f"fish:{voice}"}
        ).status_code

    assert submit(other, "private-ref") == submit(owner, "unknown") == 422
    for headers in (owner, other):
        ids = {row["id"] for row in client.get("/v1/voices", headers=headers).json()}
        assert "fish:harbor" in ids and ("fish:private-ref" in ids) == (headers == owner)
        assert submit(headers, "server") == submit(headers, "harbor") == 202
    assert submit(owner, "private-ref") == 202
    channel = client.post(
        "/v1/channels",
        headers=other,
        json={"slug": "claims", "name": "Claims", "config": {"voice": "fish:private-ref"}},
    )
    assert channel.status_code == 201
    assert (
        client.post(
            "/v1/jobs", headers=other, json={"topic": "Ocean habitats", "channel_id": channel.json()["id"]}
        ).status_code
        == 422
    )


def test_fish_worker_rechecks_queued_references_and_revocation():
    from video_studio.jobs import _job_providers

    owner, other = uuid.uuid4(), uuid.uuid4()
    cfg = Settings(
        tts_provider="fish_audio",
        fish_api_key="fixture",
        fish_audio_voice="fish:server",
        fish_audio_public_voices={"public-ref": "Harbor"},
        fish_audio_tenant_voices={owner: {"private-ref": "Mine"}},
    )
    for tenant_id, ref in ((other, "fish:private-ref"), (owner, "fish:unknown"), (other, "private-ref")):
        with pytest.raises(ProviderError, match="approved") as exc:
            _job_providers(cfg, None, tenant_id, {"voice": ref})
        assert not exc.value.retryable
    for ref in ("server", "public-ref", "private-ref"):
        assert _job_providers(cfg, None, owner, {"voice": f"fish:{ref}"}).tts.voice == ref
    cfg.fish_audio_tenant_voices.clear()
    with pytest.raises(ProviderError, match="approved"):
        _job_providers(cfg, None, owner, {"voice": "fish:private-ref"})


def test_fish_render_spec_checks_reference_before_queue_and_materialization(monkeypatch, tmp_path):
    from video_studio.provider_materialize import materialize_provider_clip
    from video_studio.render import RenderError
    from video_studio.render_spec import RenderSpec
    from video_studio.render_spec_api import _provider_render_errors

    cfg = Settings(fish_api_key="fixture", fish_audio_voice="server")
    monkeypatch.setattr("video_studio.render_spec_api.get_settings", lambda: cfg)
    spec = RenderSpec.model_validate(
        {
            "schema_version": "1",
            "tracks": [
                {
                    "id": "voice",
                    "kind": "audio",
                    "clips": [
                        {
                            "kind": "audio",
                            "start_ms": 0,
                            "in_ms": 0,
                            "out_ms": 1000,
                            "provider": {
                                "name": "fish_audio",
                                "kind": "tts",
                                "voice": "not-approved",
                                "prompt": "Hello",
                            },
                        }
                    ],
                }
            ],
        }
    )
    assert any("approved" in err.message for err in _provider_render_errors(spec))
    with pytest.raises(RenderError, match="approved"):
        materialize_provider_clip(
            spec.tracks[0].clips[0].provider,
            clip_kind="audio",
            dest_dir=tmp_path,
            dest_stem="voice",
            width=1080,
            height=1920,
            duration_ms=1000,
            settings=cfg,
            provider_overrides={"fish_audio": lambda *a, **kw: pytest.fail("unauthorized provider dispatch")},
        )


def test_dialogue_and_tools_check_tenant_fish_references(tmp_path):
    from video_studio.dialogue import SpeakerSpec, validate_speaker_voice
    from video_studio.jobs import _speaker_tts_factory
    from video_studio.tools.base import ToolInputError
    from video_studio.tools.registry import get_tool

    owner, other = uuid.uuid4(), uuid.uuid4()
    cfg = Settings(
        tts_provider="fish_audio",
        fish_api_key="fixture",
        data_dir=tmp_path,
        fish_audio_tenant_voices={owner: {"mine": "Mine"}},
    )
    speaker = SpeakerSpec(id="host", name="Host", voice="mine")
    assert "approved" in validate_speaker_voice(cfg, speaker, tenant_id=other)
    assert validate_speaker_voice(cfg, speaker, tenant_id=owner) is None
    with pytest.raises(ProviderError, match="approved"):
        _speaker_tts_factory(cfg, other)("mine", 1.0)
    assert _speaker_tts_factory(cfg, owner)("mine", 1.0).voice == "mine"
    for name in ("tts", "talking-photo"):
        params = {"text": "Hello", "voice": "mine"}
        with pytest.raises(ToolInputError, match="approved"):
            get_tool(name, tenant_id=other, settings=cfg).validate_params(params)
        get_tool(name, tenant_id=owner, settings=cfg).validate_params(params)


def test_g58_channel_config_and_fish_voice_validation():
    assert ChannelConfig(voice="fish:sample_123").voice == "fish:sample_123"

    fish_cfg = Settings(_env_file=None, tts_provider="fish_audio", fish_audio_voice="sample_123")
    assert voices.check_choice(fish_cfg, "fish:sample_123") is None
    assert voices.check_choice(fish_cfg, "other:sample_123") is not None


def test_g58_api_fish_channel_inheritance_and_custom_voice_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    _, owner = make_tenant()
    _, other = make_tenant()

    # Server configured for Fish Audio accepts channel inheritance with fish: voice without listing account voices.
    fish_settings = Settings(
        _env_file=None, tts_provider="fish_audio", fish_api_key="fish-key", fish_audio_voice="sample_fish"
    )
    monkeypatch.setattr("video_studio.api.get_settings", lambda: fish_settings)
    fish_voices = client.get("/v1/voices", headers=owner)
    assert fish_voices.status_code == 200
    assert not any(v.get("provider") == "fish_audio" for v in fish_voices.json())

    chan = client.post(
        "/v1/channels",
        json={"name": "Fish Channel", "slug": "fish-chan", "config": {"voice": "fish:sample_fish"}},
        headers=owner,
    )
    assert chan.status_code == 201, chan.text
    chan_id = chan.json()["id"]
    inherited = client.post("/v1/jobs", json={"topic": "Ocean waves", "channel_id": chan_id}, headers=owner)
    assert inherited.status_code == 202, inherited.text

    # Cross-tenant isolation: other tenant cannot see or bind owner's private custom voices.
    designed = client.post(
        "/v1/voice-studio/voices/design",
        json={"name": "Private Narrator", "description": "Warm calm narrator voice"},
        headers=owner,
    )
    assert designed.status_code == 201, designed.text
    custom_vid = f"custom:{designed.json()['id']}"
    assert any(v["id"] == custom_vid for v in client.get("/v1/voices", headers=owner).json())
    assert not any(v["id"] == custom_vid for v in client.get("/v1/voices", headers=other).json())
    assert (
        client.post(
            "/v1/channels",
            headers=other,
            json={"name": "Cross Custom", "slug": "cross-custom", "config": {"voice": custom_vid}},
        ).status_code
        == 404
    )


def test_r5_p1_4_fish_rejects_kokoro_voice_explicit_and_inherited(client, make_tenant, monkeypatch):
    """Round 5 P1 #4: Fish Audio requires `fish:` on API and channel voice selections while keeping
    raw reference IDs for the server default."""
    from video_studio.providers.fish_audio_tts import resolve_fish_voice

    fish_cfg = Settings(
        _env_file=None,
        tts_provider="fish_audio",
        fish_api_key="fixture",
        fish_audio_voice="raw_server_ref",
        fish_audio_public_voices={"harbor": "Harbor"},
    )
    assert voices.check_choice(fish_cfg, "fish:harbor") is None
    assert voices.check_choice(fish_cfg, "af_heart") is not None
    assert voices.check_choice(fish_cfg, "harbor") is not None
    assert resolve_fish_voice("fish:harbor", "raw_server_ref") == "harbor"
    assert resolve_fish_voice(None, "raw_server_ref") == "raw_server_ref"
    assert resolve_fish_voice("af_heart", "raw_server_ref") == "raw_server_ref"

    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    monkeypatch.setattr("video_studio.api.get_settings", lambda: fish_cfg)
    _, owner = make_tenant()

    # Explicit voice on POST /v1/jobs: fish: accepted, bare Kokoro ID rejected.
    assert (
        client.post(
            "/v1/jobs", headers=owner, json={"topic": "Pelicans at the coast", "voice": "fish:harbor"}
        ).status_code
        == 202
    )
    assert (
        client.post("/v1/jobs", headers=owner, json={"topic": "Pelicans at the coast", "voice": "af_heart"}).status_code
        == 422
    )

    # Inherited channel voice on POST /v1/jobs: Kokoro channel voice rejected on Fish server.
    kokoro_chan = client.post(
        "/v1/channels",
        headers=owner,
        json={"name": "Kokoro Channel", "slug": "kokoro-chan", "config": {"voice": "af_heart"}},
    )
    assert kokoro_chan.status_code == 201, kokoro_chan.text
    assert (
        client.post(
            "/v1/jobs",
            headers=owner,
            json={"topic": "Pelicans at the coast", "channel_id": kokoro_chan.json()["id"]},
        ).status_code
        == 422
    )
