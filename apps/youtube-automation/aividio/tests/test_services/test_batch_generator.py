"""Tests for BatchVideoGenerator topic-idea generation across LLM providers."""

from __future__ import annotations

import json
from types import SimpleNamespace

from aividio.batch.generator import BatchVideoGenerator
from aividio.config.settings import Settings


def _settings() -> Settings:
    return Settings(_env_file=None, anthropic_api_key="k", fireworks_api_key="fw")


def _fake_profile():
    return SimpleNamespace(
        name="Test Channel",
        niche="philosophy",
        target_audience="thinkers",
        content=SimpleNamespace(tone="calm", script_style="essay", typical_topics=[]),
    )


class TestGenerateTopicIdeas:
    def test_returns_parsed_ideas(self, mocker):
        gen = BatchVideoGenerator(settings=_settings())
        mocker.patch.object(gen, "_resolve_profile", return_value=_fake_profile())
        fake_llm = mocker.MagicMock()
        fake_llm.chat_json.return_value = json.dumps({
            "ideas": [
                {
                    "topic": "the shadow",
                    "angle": "what we disown",
                    "content_type": "explainer",
                    "estimated_interest": 0.9,
                    "reasoning": "evergreen",
                }
            ]
        })
        mocker.patch("aividio.batch.generator.create_llm", return_value=fake_llm)

        ideas = gen.generate_topic_ideas("Test Channel", count=1, provider="fireworks")

        assert ideas == [{
            "topic": "the shadow",
            "angle": "what we disown",
            "content_type": "explainer",
            "estimated_interest": 0.9,
            "reasoning": "evergreen",
        }]
        fake_llm.chat_json.assert_called_once()
        kwargs = fake_llm.chat_json.call_args.kwargs
        assert kwargs["max_tokens"] == 8192
        assert "Test Channel" in kwargs["user"]

    def test_provider_passed_to_create_llm(self, mocker):
        gen = BatchVideoGenerator(settings=_settings())
        mocker.patch.object(gen, "_resolve_profile", return_value=_fake_profile())
        create_llm = mocker.patch("aividio.batch.generator.create_llm")
        create_llm.return_value.chat_json.return_value = json.dumps({"ideas": []})

        gen.generate_topic_ideas("Test Channel", count=2, provider="fireworks")

        create_llm.assert_called_once_with(provider="fireworks", settings=gen.settings)

    def test_invalid_json_raises(self, mocker):
        gen = BatchVideoGenerator(settings=_settings())
        mocker.patch.object(gen, "_resolve_profile", return_value=_fake_profile())
        fake_llm = mocker.MagicMock()
        fake_llm.chat_json.return_value = "not json at all"
        mocker.patch("aividio.batch.generator.create_llm", return_value=fake_llm)

        import pytest

        with pytest.raises(ValueError, match="not valid JSON"):
            gen.generate_topic_ideas("Test Channel")

    def test_missing_ideas_key_raises(self, mocker):
        gen = BatchVideoGenerator(settings=_settings())
        mocker.patch.object(gen, "_resolve_profile", return_value=_fake_profile())
        fake_llm = mocker.MagicMock()
        fake_llm.chat_json.return_value = json.dumps({"wrong_key": []})
        mocker.patch("aividio.batch.generator.create_llm", return_value=fake_llm)

        import pytest

        with pytest.raises(ValueError, match="ideas"):
            gen.generate_topic_ideas("Test Channel")
