"""LLM-provider plumbing tests for the seo/content consumers.

Before the migration, these modules built their own Anthropic clients and had
no ``provider`` parameter — these tests fail until they route through
``aividio.services.llm.create_llm``.
"""

from __future__ import annotations

import json

import pytest

from aividio.config.settings import Settings
from aividio.content.planner import ContentPlanner
from aividio.seo.hashtags import HashtagGenerator
from aividio.seo.optimizer import SEOOptimizer


def _settings() -> Settings:
    return Settings(_env_file=None, anthropic_api_key="k", fireworks_api_key="fw")


class TestSEOOptimizer:
    def test_constructor_passes_provider_to_factory(self, mocker):
        create = mocker.patch("aividio.seo.optimizer.create_llm")
        SEOOptimizer(settings=_settings(), provider="fireworks")
        create.assert_called_once()
        kwargs = create.call_args.kwargs
        assert kwargs["provider"] == "fireworks"
        assert kwargs["settings"].fireworks_api_key.get_secret_value() == "fw"

    def test_optimize_title_parses_and_sorts(self, mocker):
        create = mocker.patch("aividio.seo.optimizer.create_llm")
        create.return_value.chat_json.return_value = json.dumps([
            {"title": "Shadow Work 101", "estimated_ctr_score": 0.5, "power_words_used": []},
            {"title": "Best Shadow Work Guide", "estimated_ctr_score": 0.9, "power_words_used": ["Best"]},
        ])
        opt = SEOOptimizer(settings=_settings(), provider="fireworks")
        titles = opt.optimize_title("Shadow Work 101", "shadow work", "philosophy")
        assert titles[0]["title"] == "Best Shadow Work Guide"   # sorted desc
        assert titles[0]["character_count"] == len("Best Shadow Work Guide")
        assert create.return_value.chat_json.call_count == 1

    def test_invalid_json_raises(self, mocker):
        create = mocker.patch("aividio.seo.optimizer.create_llm")
        create.return_value.chat_json.return_value = "not json"
        opt = SEOOptimizer(settings=_settings())
        with pytest.raises(ValueError, match="not valid JSON"):
            opt.keyword_research("shadow work", "philosophy")

    def test_hashtag_subgenerator_gets_provider(self, mocker):
        create = mocker.patch("aividio.seo.optimizer.create_llm")
        mocker.patch("aividio.seo.hashtags.create_llm")
        SEOOptimizer(settings=_settings(), provider="openai")
        hashtag_create = mocker.patch(
            "aividio.seo.hashtags.create_llm", create.return_value
        )  # ensure HashtagGenerator is constructed via factory too
        SEOOptimizer(settings=_settings(), provider="openai")
        hashtag_create.assert_called_once()


class TestHashtagGenerator:
    def test_generate_uses_llm_factory(self, mocker):
        create = mocker.patch("aividio.seo.hashtags.create_llm")
        create.return_value.chat_json.return_value = json.dumps(["shadow work", "self", "jung"])
        gen = HashtagGenerator(settings=_settings(), provider="fireworks")
        tags = gen.generate(script={"title": "Shadow Work"}, platform="youtube")
        assert tags == ["#shadow work", "#self", "#jung"]
        kwargs = create.call_args.kwargs
        assert kwargs["provider"] == "fireworks"

    def test_unknown_platform_still_raises(self, mocker):
        mocker.patch("aividio.seo.hashtags.create_llm")
        gen = HashtagGenerator(settings=_settings())
        with pytest.raises(ValueError, match="Unsupported platform"):
            gen.generate(script={"title": "x"}, platform="myspace")


class TestContentPlanner:
    def test_calendar_uses_llm_output(self, mocker):
        from types import SimpleNamespace

        create = mocker.patch("aividio.content.planner.create_llm")
        create.return_value.chat_json.return_value = json.dumps([
            {"date": "2026-09-22", "topic": "the shadow", "title": "The Shadow",
             "format": "explainer", "content_type": "evergreen",
             "keywords": ["jung"], "priority": "high"},
        ])
        planner = ContentPlanner(settings=_settings(), provider="fireworks")
        profile = SimpleNamespace(
            niche="philosophy",
            content=SimpleNamespace(tone="calm", typical_topics=[]),
            target_audience="thinkers",
        )
        mocker.patch.object(planner, "_resolve_channel", return_value=(None, profile))
        mocker.patch.object(planner, "_get_existing_topics", return_value=[])
        calendar = planner.generate_content_calendar("Test", weeks=1, videos_per_week=1)
        assert calendar[0]["title"] == "The Shadow"
        kwargs = create.call_args.kwargs
        assert kwargs["provider"] == "fireworks"

    def test_constructor_passes_default_provider_when_none(self, mocker):
        create = mocker.patch("aividio.content.planner.create_llm")
        ContentPlanner(settings=_settings())
        kwargs = create.call_args.kwargs
        assert kwargs["provider"] is None
