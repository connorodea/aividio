"""Backfill for `fish-agent setup` (cli.py `_fish_agent`). The Fish Audio client is replaced by a fake that records the
provisioning arguments, so nothing leaves the machine. status and bind-whatsapp are covered by
test_fish_voice_agent.py; this file covers setup."""

import json

import pytest

import video_studio.fish_agent as fa_mod
from video_studio import cli
from video_studio.fish_agent import DEFAULT_AGENT_NAME, FishAgentError

PROVISIONED = {"agent_id": "ag_9", "published": True, "webhook_tools": ["research_topic"]}


class FakeFishClient:
    """Stands in for FishAgentClient: records the key it was built with and the provisioning call."""

    built_with: list[str] = []
    provision_calls: list[dict] = []
    provision_error: Exception | None = None

    def __init__(self, api_key):
        FakeFishClient.built_with.append(api_key)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def provision_studio_agent(self, **kwargs):
        FakeFishClient.provision_calls.append(kwargs)
        if FakeFishClient.provision_error is not None:
            raise FakeFishClient.provision_error
        return dict(PROVISIONED)


@pytest.fixture
def fish(monkeypatch):
    FakeFishClient.built_with = []
    FakeFishClient.provision_calls = []
    FakeFishClient.provision_error = None
    monkeypatch.setattr(fa_mod, "FishAgentClient", FakeFishClient)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    return FakeFishClient


def test_setup_passes_every_flag_to_the_provisioner(fish, capsys):
    argv = [
        "fish-agent",
        "setup",
        "--studio-url",
        "https://studio.example",
        "--studio-api-key",
        "vs_tenant_key",
        "--fish-api-key",
        "fk_test",
        "--agent-id",
        "ag_1",
        "--name",
        "Desk Agent",
        "--voice-id",
        "voice_1",
        "--tts-model",
        "s2.1-pro",
        "--webhook-secret",
        "hmac-secret",
        "--phone-number-id",
        "ph_1",
        "--no-publish",
    ]
    assert cli.main(argv) == 0
    assert fish.built_with == ["fk_test"]
    (call,) = fish.provision_calls
    assert call["studio_base_url"] == "https://studio.example"
    assert call["studio_api_key"] == "vs_tenant_key"
    assert call["agent_id"] == "ag_1"
    assert call["agent_name"] == "Desk Agent"
    assert call["voice_id"] == "voice_1"
    assert call["tts_model"] == "s2.1-pro"
    assert call["webhook_secret"] == "hmac-secret"
    assert call["phone_number_id"] == "ph_1"
    assert call["publish"] is False
    assert json.loads(capsys.readouterr().out) == PROVISIONED


def test_setup_defaults_name_publish_and_takes_the_studio_key_from_the_environment(fish, monkeypatch, capsys):
    monkeypatch.setenv("VS_API_KEY", "vs_env_key")
    assert cli.main(["fish-agent", "setup", "--fish-api-key", "fk_test"]) == 0
    (call,) = fish.provision_calls
    assert call["studio_api_key"] == "vs_env_key"
    assert call["studio_base_url"] is None
    assert call["agent_name"] == DEFAULT_AGENT_NAME
    assert call["publish"] is True
    assert call["agent_id"] is None and call["phone_number_id"] is None
    assert json.loads(capsys.readouterr().out) == PROVISIONED


def test_a_failed_provisioning_call_exits_1_with_the_error(fish, capsys):
    fish.provision_error = FishAgentError("Fish Audio refused the agent update", status_code=422)
    assert cli.main(["fish-agent", "setup", "--fish-api-key", "fk_test", "--no-publish"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "error: Fish Audio refused the agent update" in captured.err


def test_setup_rejects_a_tts_model_flag_without_a_value(fish, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["fish-agent", "setup", "--tts-model"])
    assert exc.value.code == 2
    assert fish.provision_calls == []
