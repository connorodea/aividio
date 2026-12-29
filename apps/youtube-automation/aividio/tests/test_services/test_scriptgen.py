"""Tests for LLM script-generation providers (claude / openai / fireworks)."""

import pytest

from aividio.config.settings import Settings
from aividio.services.scriptgen import create_script_generator
from aividio.services.scriptgen.fireworks import FireworksScriptGenerator


def _settings(**overrides) -> Settings:
    kwargs = {
        "anthropic_api_key": "",
        "openai_api_key": "",
        "fireworks_api_key": "",
    }
    kwargs.update(overrides)
    return Settings(_env_file=None, **kwargs)


class TestFactory:
    def test_unknown_provider_raises(self):
        with pytest.raises(ValueError):
            create_script_generator("nope", settings=_settings())

    def test_fireworks_requires_key(self):
        with pytest.raises(ValueError, match="fireworks_api_key"):
            create_script_generator("fireworks", settings=_settings())

    def test_fireworks_builds_openai_compat_client(self, mocker):
        fake = mocker.patch("aividio.services.scriptgen.openai_gen.openai.OpenAI")
        gen = create_script_generator("fireworks", settings=_settings(fireworks_api_key="fw"))
        assert isinstance(gen, FireworksScriptGenerator)
        assert gen.MODEL == "accounts/fireworks/models/deepseek-v4p1-flash"
        assert gen.BASE_URL == "https://api.fireworks.ai/inference/v1"
        assert fake.called
        _, kwargs = fake.call_args
        assert kwargs["api_key"] == "fw"
        assert kwargs["base_url"] == "https://api.fireworks.ai/inference/v1"

    def test_fireworks_reads_model_override_from_settings(self, mocker):
        mocker.patch("aividio.services.scriptgen.openai_gen.openai.OpenAI")
        gen = create_script_generator(
            "fireworks",
            settings=_settings(fireworks_api_key="fw", fireworks_model="custom/model"),
        )
        assert gen.MODEL == "custom/model"

    def test_default_still_claude(self, mocker):
        from aividio.services.scriptgen.claude import ClaudeScriptGenerator
        mocker.patch("aividio.services.scriptgen.claude.anthropic.Anthropic")

        gen = create_script_generator(None, settings=_settings(anthropic_api_key="k"))
        assert isinstance(gen, ClaudeScriptGenerator)
