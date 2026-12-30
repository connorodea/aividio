"""Tests for the provider-aware LLM chat helper (claude / openai / fireworks)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from aividio.config.settings import Settings
from aividio.services.llm import create_llm


def _settings(**overrides) -> Settings:
    kwargs = {
        "anthropic_api_key": "",
        "openai_api_key": "",
        "fireworks_api_key": "",
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)


def _openai_resp(text: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))]
    )


class TestCreateLLM:
    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError):
            create_llm("nope", settings=_settings())

    def test_missing_key_raises(self):
        with pytest.raises(ValueError, match="fireworks_api_key"):
            create_llm("fireworks", settings=_settings())

    def test_fireworks_targets_serverless_endpoint(self, mocker):
        fake = mocker.patch("aividio.services.llm.openai.OpenAI")
        fake.return_value.chat.completions.create.return_value = _openai_resp('{"ideas": []}')

        llm = create_llm("fireworks", settings=_settings(fireworks_api_key="fw"))
        out = llm.chat_json(system="s", user="u", max_tokens=100)

        assert out == '{"ideas": []}'
        _, client_kwargs = fake.call_args
        assert client_kwargs["api_key"] == "fw"
        assert client_kwargs["base_url"] == "https://api.fireworks.ai/inference/v1"

        create_kwargs = fake.return_value.chat.completions.create.call_args.kwargs
        assert create_kwargs["model"] == "accounts/fireworks/models/deepseek-v4p1-flash"
        assert create_kwargs["response_format"] == {"type": "json_object"}
        assert create_kwargs["max_tokens"] == 100

    def test_openai_provider(self, mocker):
        fake = mocker.patch("aividio.services.llm.openai.OpenAI")
        fake.return_value.chat.completions.create.return_value = _openai_resp('{"ideas": []}')

        llm = create_llm("openai", settings=_settings(openai_api_key="sk"))

        assert llm.chat_json(system="s", user="u", max_tokens=50) == '{"ideas": []}'
        _, client_kwargs = fake.call_args
        assert client_kwargs["base_url"] is None

    def test_claude_provider(self, mocker):
        from anthropic.types import TextBlock

        fake = mocker.patch("aividio.services.llm.anthropic.Anthropic")
        fake.return_value.messages.create.return_value = SimpleNamespace(
            content=[TextBlock(type="text", text='{"ideas": []}')]
        )

        llm = create_llm("claude", settings=_settings(anthropic_api_key="k"))
        out = llm.chat_json(system="s", user="u", max_tokens=50)

        assert out == '{"ideas": []}'
        _, client_kwargs = fake.call_args
        assert client_kwargs["api_key"] == "k"

    def test_defaults_to_settings_provider(self, mocker):
        mocker.patch("aividio.services.llm.openai.OpenAI").return_value \
            .chat.completions.create.return_value = _openai_resp('{"ideas": []}')
        llm = create_llm(None, settings=_settings(fireworks_api_key="fw", default_llm_provider="fireworks"))
        assert type(llm).__name__ == "OpenAICompatProvider"
