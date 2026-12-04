"""Offline contract and narration path checks for Fish Audio."""

import io
import json
import subprocess
import wave

import httpx
import pytest
from pydantic import ValidationError

from vidmation.config.profiles import ChannelProfile, VoiceConfig
from vidmation.config.settings import Settings
from vidmation.models.video import VideoFormat
from vidmation.pipeline.context import PipelineContext
from vidmation.pipeline.stages import stage_tts
from vidmation.services.tts.fish_audio import FishAudioTTS


def settings(**kwargs):
    return Settings(_env_file=None, fish_audio_api_key="test-token", **kwargs)


@pytest.fixture
def audio():
    audio_bytes = io.BytesIO()
    with wave.open(audio_bytes, "wb") as sample:
        sample.setnchannels(1)
        sample.setsampwidth(2)
        sample.setframerate(8_000)
        sample.writeframes(b"\0" * 4_000)
    return audio_bytes.getvalue()


@pytest.fixture
def mp3(audio):
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-f", "wav", "-i", "pipe:0", "-f", "mp3", "pipe:1"],
        input=audio,
    )


def test_pcm_audio_uses_model_reference_and_speed(audio, tmp_path):
    def serve(request):
        assert request.url == "https://api.fish.audio/v1/tts"
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert request.headers["model"] == "s2.1-pro-free"
        assert json.loads(request.content) == {
            "text": "Narration cue",
            "format": "wav",
            "reference_id": "profile-voice-id",
            "prosody": {"speed": 0.9},
        }
        return httpx.Response(200, content=audio)

    engine = FishAudioTTS(settings(fish_audio_reference_id="environment-voice-id"), transport=httpx.MockTransport(serve))
    destination = tmp_path / "narration.wav"
    path, duration = engine.synthesize("Narration cue", VoiceConfig(voice_id="profile-voice-id", speed=.9), destination)
    assert path == destination
    assert duration == pytest.approx(.25)
    assert path.read_bytes() == audio


@pytest.mark.parametrize(("status", "body", "error"), [(402, b'{"reason":"credit"}', "HTTP 402"), (200, b"<html>", "invalid audio")])
def test_failed_provider_response_keeps_previous_output(tmp_path, status, body, error):
    attempts = []

    def serve(request):
        attempts.append(request)
        return httpx.Response(status, content=body)

    destination = tmp_path / "voiceover.wav"
    destination.write_bytes(b"previous output")
    engine = FishAudioTTS(settings(), transport=httpx.MockTransport(serve))
    with pytest.raises(RuntimeError, match=error):
        engine.synthesize("Test phrase", VoiceConfig(), destination)
    assert destination.read_bytes() == b"previous output"
    assert len(attempts) == 1


def test_model_is_validated_and_missing_key_fails_early():
    with pytest.raises(ValidationError):
        settings(fish_audio_model="invalid-model")
    with pytest.raises(ValueError, match="VIDMATION_FISH_AUDIO_API_KEY"):
        FishAudioTTS(Settings(_env_file=None, fish_audio_api_key=""))


def test_voice_listing_uses_licensed_models():
    def serve(request):
        assert request.method == "GET" and request.url.path == "/model"
        assert dict(request.url.params) == {"licensed": "true", "page_size": "50"}
        return httpx.Response(200, json={"items": [{"_id": "voice-id", "title": "Voice"}, {"title": "missing ID"}]})

    engine = FishAudioTTS(settings(), transport=httpx.MockTransport(serve))
    assert engine.list_voices() == [{"voice_id": "voice-id", "name": "Voice"}]


def test_worker_cli_and_agent_use_fish_when_the_profile_inherits_defaults(tmp_path, monkeypatch, mp3):
    from typer.testing import CliRunner
    from vidmation.agent.orchestrator import AgentOrchestrator
    from vidmation.agent.registry import ToolRegistry
    from vidmation.agent.tools import AgentToolkit
    from vidmation.cli import generate
    from vidmation.services.tts import fish_audio

    requests = []

    def serve(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, content=mp3)

    monkeypatch.setattr(
        fish_audio,
        "FishAudioTTS",
        lambda *, settings: FishAudioTTS(settings, transport=httpx.MockTransport(serve)),
    )
    cfg = settings(fish_audio_reference_id="default-voice-id", anthropic_api_key="test-key")
    profile = ChannelProfile()
    context = PipelineContext(
        video_id="test-video",
        channel_profile=profile,
        topic="JPEG",
        format=VideoFormat.LANDSCAPE,
        work_dir=tmp_path / "worker",
        script={"hook": "Read the first line.", "sections": [{"narration": "Read the second line."}]},
    )
    stage_tts(context, cfg)
    assert context.voiceover_path.read_bytes() == mp3
    assert context.voiceover_duration > 0
    script = tmp_path / "script.json"
    script.write_text(json.dumps(context.script))
    output = tmp_path / "cli.mp3"
    monkeypatch.setattr(generate, "init_db", lambda: None)
    monkeypatch.setattr(generate, "get_settings", lambda: cfg)
    monkeypatch.setattr(generate, "_resolve_profile", lambda _: profile)
    result = CliRunner().invoke(generate.generate_app, ["voiceover", "--script-file", str(script), "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert output.read_bytes() == mp3
    registry = ToolRegistry(cfg, profile)
    speech = registry.get_tool("synthesize_speech")
    assert speech.input_schema["properties"]["provider"]["default"] == "fish_audio"
    assert speech.requires_api_key is None
    agent_path = tmp_path / "agent.mp3"
    reply = json.loads(registry.execute("synthesize_speech", text=requests[0]["text"], output_path=str(agent_path)))
    assert reply["path"] == str(agent_path), reply
    assert agent_path.read_bytes() == mp3
    monkeypatch.setattr("vidmation.agent.orchestrator.anthropic.Anthropic", lambda **kwargs: object())
    monkeypatch.setattr("vidmation.agent.tools.get_tracker", lambda: None)
    orchestrator = AgentOrchestrator(cfg)
    definition = next(tool for tool in orchestrator.tools if tool["name"] == "generate_voiceover")
    provider = definition["input_schema"]["properties"]["provider"]
    assert "fish_audio" in provider["enum"]
    assert "default" not in provider
    toolkit = AgentToolkit(cfg, profile, context)
    monkeypatch.setattr(toolkit, "_track", lambda *args, **kwargs: None)
    assert "Provider: fish_audio" in toolkit.execute("generate_voiceover", {})
    assert len(requests) == 4
    assert all(request == requests[0] for request in requests)
    assert requests[0]["text"] == "Read the first line.\n\nRead the second line."
    assert requests[0]["reference_id"] == "default-voice-id"
