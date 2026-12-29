"""Regression tests for Fish Audio voice references, channel voice inheritance, and tenant voice isolation."""

from __future__ import annotations

from video_studio import voices
from video_studio.channels import ChannelConfig
from video_studio.config import Settings


def test_g58_channel_config_and_fish_voice_validation():
    assert ChannelConfig(voice="fish:sample_123").voice == "fish:sample_123"

    fish_cfg = Settings(_env_file=None, tts_provider="fish_audio")
    assert voices.check_choice(fish_cfg, "fish:sample_123") is None
    assert voices.check_choice(fish_cfg, "other:sample_123") is not None


def test_g58_api_fish_channel_inheritance_and_custom_voice_isolation(client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", lambda *a, **kw: None)
    _, owner = make_tenant()
    _, other = make_tenant()

    # Server configured for Fish Audio accepts channel inheritance with fish: voice without listing account voices.
    fish_settings = Settings(_env_file=None, tts_provider="fish_audio", fish_api_key="fish-key")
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
