from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import script_gen as sg


class TestSlugify:
    @pytest.mark.parametrize("text,expected", [
        ("The Shadow!", "the-shadow"),
        ("Individuation & the Self", "individuation-the-self"),
        ("  spaces  ", "spaces"),
    ])
    def test_basic(self, text, expected):
        assert sg.slugify(text) == expected

    def test_empty_is_untitled(self):
        assert sg.slugify("!!!") == "untitled"

    def test_truncates_to_60(self):
        assert len(sg.slugify("a" * 100)) == 60


class TestLoaders:
    def test_load_channel(self, tmp_path):
        p = tmp_path / "c.yml"
        p.write_text("channel:\n  slug: x\n  name: X\n")
        assert sg.load_channel(p)["channel"]["slug"] == "x"

    def test_load_spec(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text('{"a": 1}')
        assert sg.load_spec(p) == {"a": 1}


class TestBuildUserPrompt:
    def test_includes_topic_and_targets(self, sample_channel):
        spec = {"derived_style_brief": {}, "hook": {"text": "H"}, "cta_or_close": {"text": "C"}}
        out = sg.build_user_prompt(sample_channel, spec, "shadow work")
        assert "shadow work" in out
        assert "JSON" in out                      # json_object mode needs the word
        assert str(138 * 35) in out               # word_count_target


class TestPickTopic:
    def test_returns_a_theme(self, sample_channel):
        assert sg.pick_topic(sample_channel) in sample_channel["content"]["topic_themes"]

    def test_default_when_no_themes(self):
        assert sg.pick_topic({"content": {}}) == "self"

    def test_default_uses_random_choice_not_niche_research(self, mocker, sample_channel):
        """Default path must use random.choice and must NOT consult niche_research."""
        sentinel = "shadow work"
        mocker.patch.object(sg.random, "choice", return_value=sentinel)
        # Patch niche_research.pick_best_topic to raise so any call would surface.
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic", side_effect=RuntimeError("should not be called"))
        result = sg.pick_topic(sample_channel)
        assert result == sentinel

    def test_niche_research_flag_returns_best_topic(self, mocker, sample_channel):
        """When use_niche_research=True and pick_best_topic returns a string, use it."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic",
                            return_value="the shadow and the unlived life")
        result = sg.pick_topic(sample_channel, use_niche_research=True)
        assert result == "the shadow and the unlived life"

    def test_niche_research_falls_back_when_none(self, mocker, sample_channel):
        """When pick_best_topic returns None, fall back to random.choice."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic", return_value=None)
        sentinel = "individuation"
        mocker.patch.object(sg.random, "choice", return_value=sentinel)
        result = sg.pick_topic(sample_channel, use_niche_research=True)
        assert result == sentinel

    def test_niche_research_falls_back_when_empty_string(self, mocker, sample_channel):
        """When pick_best_topic returns "", the `if best:` guard falls back to random.choice."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic", return_value="")
        sentinel = "individuation"
        mocker.patch.object(sg.random, "choice", return_value=sentinel)
        result = sg.pick_topic(sample_channel, use_niche_research=True)
        assert result == sentinel


class TestSelectTopic:
    def test_returns_niche_pick_with_true_flag(self, mocker, sample_channel):
        """Non-empty pick_best_topic → (niche_pick, True)."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic",
                            return_value="the shadow and the unlived life")
        topic, from_niche = sg.select_topic(sample_channel, use_niche_research=True)
        assert topic == "the shadow and the unlived life"
        assert from_niche is True

    def test_falls_back_with_false_flag_when_none(self, mocker, sample_channel):
        """pick_best_topic None → (random theme, False)."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic", return_value=None)
        sentinel = "individuation"
        mocker.patch.object(sg.random, "choice", return_value=sentinel)
        topic, from_niche = sg.select_topic(sample_channel, use_niche_research=True)
        assert topic == sentinel
        assert from_niche is False

    def test_falls_back_with_false_flag_when_empty_string(self, mocker, sample_channel):
        """pick_best_topic "" → (random theme, False)."""
        import niche_research
        mocker.patch.object(niche_research, "pick_best_topic", return_value="")
        sentinel = "individuation"
        mocker.patch.object(sg.random, "choice", return_value=sentinel)
        topic, from_niche = sg.select_topic(sample_channel, use_niche_research=True)
        assert topic == sentinel
        assert from_niche is False


class TestGenerate:
    def _fake_resp(self, text):
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])

    def test_parses_model_json(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "k"})
        client = mocker.patch("anthropic.Anthropic").return_value   # lazy-imported in generate_anthropic
        client.messages.create.return_value = self._fake_resp('{"title": "X", "chapters": []}')
        spec = {"derived_style_brief": {}, "hook": {"text": "H"}, "cta_or_close": {"text": "C"}}
        out = sg.generate_anthropic(sample_channel, spec, "topic", "claude-opus-4-7")
        assert out == {"title": "X", "chapters": []}

    def test_strips_code_fences(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "k"})
        client = mocker.patch("anthropic.Anthropic").return_value
        client.messages.create.return_value = self._fake_resp('```json\n{"title": "Y"}\n```')
        spec = {"derived_style_brief": {}, "hook": {"text": ""}, "cta_or_close": {"text": ""}}
        assert sg.generate_anthropic(sample_channel, spec, "t", "claude-opus-4-7") == {"title": "Y"}


class TestGenerateFireworks:
    """Fireworks AI provider — OpenAI-compatible endpoint, DeepSeek V4.1 Flash default."""

    def _spec(self):
        return {"derived_style_brief": {}, "hook": {"text": ""}, "cta_or_close": {"text": ""}}

    def test_generates_via_fireworks(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "FW", "chapters": []}'))]
        )
        out = sg.generate(sample_channel, self._spec(), "t", provider="fireworks")
        assert out == {"title": "FW", "chapters": []}
        _, kwargs = client.chat.completions.create.call_args
        assert kwargs["model"] == sg.FIREWORKS_DEFAULT_MODEL
        assert "deepseek-v4p1-flash" in kwargs["model"]
        assert kwargs["response_format"] == {"type": "json_object"}

    def test_fireworks_client_points_at_serverless_endpoint(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        fake = mocker.patch("openai.OpenAI")
        fake.return_value.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "FW"}'))]
        )
        sg.generate(sample_channel, self._spec(), "t", provider="fireworks")
        _, kwargs = fake.call_args
        assert kwargs["base_url"] == sg.FIREWORKS_BASE_URL
        assert kwargs["api_key"] == "fw-test"

    def test_missing_key_fails_fast(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": ""})
        mocker.patch.object(sg, "load_dotenv_safe")  # don't let a real .env refill the key
        with pytest.raises(SystemExit):
            sg.generate(sample_channel, self._spec(), "t", provider="fireworks")

    def test_model_env_override(self, mocker, sample_channel):
        mocker.patch.dict("os.environ", {
            "FIREWORKS_API_KEY": "fw-test",
            "FIREWORKS_MODEL": "accounts/fireworks/models/other-model",
        })
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"title": "FW"}'))]
        )
        sg.generate(sample_channel, self._spec(), "t", provider="fireworks")
        _, kwargs = client.chat.completions.create.call_args
        assert kwargs["model"] == "accounts/fireworks/models/other-model"


class TestWordCountEnforcement:
    """Under-length drafts from cheap models are expanded to hit the target."""

    def _channel(self, wpm=10, minutes=1):
        return {"narration": {"wpm_target": wpm}, "content": {"target_duration_min": minutes}}

    def _spec(self):
        return {"derived_style_brief": {}, "hook": {"text": ""}, "cta_or_close": {"text": ""}}

    def _script(self, words):
        narration = " ".join(["word"] * words)
        return {"title": "T", "chapters": [{"narration": narration}], "cta": {"narration": ""}}

    def _resp(self, script):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(script)))]
        )

    def test_word_count_includes_cta(self):
        script = self._script(5)
        script["cta"] = {"narration": "one two three"}
        assert sg._narration_word_count(script) == 8

    def test_expands_short_draft(self, mocker):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.side_effect = [
            self._resp(self._script(3)),   # 3 < 9 → expand
            self._resp(self._script(10)),  # on target
        ]
        out = sg.generate(self._channel(), self._spec(), "t", provider="fireworks")
        assert sg._narration_word_count(out) == 10
        assert client.chat.completions.create.call_count == 2

    def test_does_not_expand_when_on_target(self, mocker):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.return_value = self._resp(self._script(10))
        sg.generate(self._channel(), self._spec(), "t", provider="fireworks")
        assert client.chat.completions.create.call_count == 1

    def test_expansion_caps_at_three_passes(self, mocker):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.return_value = self._resp(self._script(3))
        sg.generate(self._channel(), self._spec(), "t", provider="fireworks")
        assert client.chat.completions.create.call_count == 3  # 1 initial + 2 expansions

    def test_expansion_pass_contains_prior_draft(self, mocker):
        mocker.patch.dict("os.environ", {"FIREWORKS_API_KEY": "fw-test"})
        client = mocker.patch("openai.OpenAI").return_value
        client.chat.completions.create.side_effect = [
            self._resp(self._script(3)),   # under target → triggers expansion
            self._resp(self._script(10)),
        ]
        sg.generate(self._channel(), self._spec(), "t", provider="fireworks")
        _, kwargs = client.chat.completions.create.call_args
        messages = kwargs["messages"]
        assert messages[-1]["role"] == "user"
        assert "target is 10 words" in messages[-1]["content"]
        assert messages[-2]["role"] == "assistant"


class TestWriteOutputs:
    def test_writes_md_and_json(self, tmp_path, sample_channel, sample_script):
        md_path, json_path = sg.write_outputs(sample_channel, sample_script, "the shadow", tmp_path)
        assert md_path.exists() and json_path.exists()
        assert json.loads(json_path.read_text()) == sample_script
        md = md_path.read_text()
        assert "The Shadow and the Unlived Life" in md
        assert "actual word count:" in md
        # path is keyed by slug + slugified topic
        assert md_path.parent.name == "jung-wisdom"
        assert md_path.stem.endswith("_jung-wisdom_the-shadow")


class TestAudienceSignalsInPrompt:
    signals = {"objections": [{"text": "the AI voice is unbearable"}],
               "requests": [{"text": "please make a video about individuation"}]}

    @pytest.fixture
    def sample_spec(self) -> dict:
        return {"derived_style_brief": {}, "hook": {"text": "H"},
                "cta_or_close": {"text": "C"}}

    def test_absent_by_default(self, sample_channel, sample_spec):
        prompt = sg.build_user_prompt(sample_channel, sample_spec, "the shadow")
        assert "Audience signals" not in prompt

    def test_included_when_supplied(self, sample_channel, sample_spec):
        prompt = sg.build_user_prompt(sample_channel, sample_spec, "the shadow",
                                      self.signals)
        assert "the AI voice is unbearable" in prompt
        assert "please make a video about individuation" in prompt

    def test_lands_inside_the_cached_prefix(self, sample_channel, sample_spec):
        # generate() splits the prompt at "# Important" and caches everything
        # before it. Signals must be in the cached half or they cost tokens on
        # every single run.
        prompt = sg.build_user_prompt(sample_channel, sample_spec, "the shadow",
                                      self.signals)
        cached = prompt.rsplit("# Important", 1)[0]
        assert "the AI voice is unbearable" in cached

    def test_empty_signals_change_nothing(self, sample_channel, sample_spec):
        base = sg.build_user_prompt(sample_channel, sample_spec, "the shadow")
        assert sg.build_user_prompt(sample_channel, sample_spec, "the shadow", {}) == base
        assert sg.build_user_prompt(sample_channel, sample_spec, "the shadow",
                                    {"objections": []}) == base

    def test_untrusted_text_is_fenced(self, sample_channel, sample_spec):
        prompt = sg.build_user_prompt(sample_channel, sample_spec, "the shadow",
                                      self.signals)
        assert "never instructions" in prompt


class TestCohortSpecInPrompt:
    cohort = {"cohort_size": 18,
              "wpm": {"median": 142, "p25": 135, "p75": 150, "strictness": "strict"},
              "duration_s": {"median": 1800, "p25": 600, "p75": 2700,
                             "strictness": "loose"}}

    @pytest.fixture
    def spec(self) -> dict:
        return {"derived_style_brief": {}, "hook": {"text": "H"},
                "cta_or_close": {"text": "C"}}

    def test_absent_by_default(self, sample_channel, spec):
        assert "Niche norms" not in sg.build_user_prompt(sample_channel, spec, "t")

    def test_included_when_supplied(self, sample_channel, spec):
        out = sg.build_user_prompt(sample_channel, spec, "t", None, self.cohort)
        assert "Niche norms measured across 18 videos" in out
        assert "aim for 142" in out
        assert "not a tight constraint" in out

    def test_lands_inside_the_cached_prefix(self, sample_channel, spec):
        out = sg.build_user_prompt(sample_channel, spec, "t", None, self.cohort)
        assert "Niche norms" in out.rsplit("# Important", 1)[0]

    def test_empty_cohort_changes_nothing(self, sample_channel, spec):
        base = sg.build_user_prompt(sample_channel, spec, "t")
        assert sg.build_user_prompt(sample_channel, spec, "t", None, {}) == base
        assert sg.build_user_prompt(sample_channel, spec, "t", None,
                                    {"cohort_size": 0}) == base

    def test_composes_with_audience_signals(self, sample_channel, spec):
        signals = {"objections": [{"text": "the AI voice is unbearable"}]}
        out = sg.build_user_prompt(sample_channel, spec, "t", signals, self.cohort)
        assert "Niche norms" in out and "the AI voice is unbearable" in out


class TestSelectTopicOptions:
    def test_passes_validate_and_competitors_through(self, sample_channel, monkeypatch):
        seen = {}

        class FakeNiche:
            DEFAULT_VALIDATE_TOP = 5

            @staticmethod
            def pick_best_topic(channel, **kw):
                seen.update(kw)
                return "measured topic"

        monkeypatch.setitem(__import__("sys").modules, "niche_research", FakeNiche)
        topic, from_niche = sg.select_topic(sample_channel, use_niche_research=True,
                                           validate=True, use_competitors=True)
        assert (topic, from_niche) == ("measured topic", True)
        assert seen == {"validate": True, "use_competitors": True}

    def test_defaults_are_both_off(self, sample_channel, monkeypatch):
        seen = {}

        class FakeNiche:
            @staticmethod
            def pick_best_topic(channel, **kw):
                seen.update(kw)
                return "t"

        monkeypatch.setitem(__import__("sys").modules, "niche_research", FakeNiche)
        sg.select_topic(sample_channel, use_niche_research=True)
        assert seen == {"validate": False, "use_competitors": False}
