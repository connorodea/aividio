"""Model routing (UPS-686): every worker text role runs on Haiku 5.5 through OpenRouter; the director's top-level
coordinator runs on the orchestrator role (GLM 5.3 by default). Offline: nothing here reaches the network."""

import os

import pytest

from video_studio.config import Settings
from video_studio.director.runner import config_from
from video_studio.research import from_settings

HAIKU = "anthropic/claude-haiku-5.5"
GLM = "z-ai/glm-5.3"
VISION = "google/gemini-3.8-flash"


@pytest.fixture(autouse=True)
def no_vs_env(monkeypatch):
    """Defaults are read from code, so an operator's VS_ variables in the test shell must not leak in."""
    for name in list(os.environ):
        if name.startswith("VS_"):
            monkeypatch.delenv(name, raising=False)


def fresh(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def test_every_worker_text_role_defaults_to_haiku():
    s = fresh()
    assert s.openrouter_model == HAIKU  # scripts, and the fallback for research
    assert s.director_writer_model == HAIKU
    assert s.director_judge_model == HAIKU
    assert s.director_cheap_model == HAIKU
    assert s.research_model == "" and s.research_verify_model == ""  # empty = openrouter_model, which is Haiku
    assert s.director_vision_model == VISION  # kept: nothing in the repo shows Haiku 5.5 accepts images
    assert s.orchestrator_model == GLM


def test_research_roles_resolve_to_haiku_when_unset(tmp_path):
    r = from_settings(fresh(data_dir=tmp_path, openrouter_api_key="k", research="on", script_provider="openrouter"))
    assert r.config.models == {"research": HAIKU, "script": HAIKU, "verify": HAIKU}


def test_director_config_sends_workers_to_haiku_and_only_the_orchestrator_to_glm():
    assert config_from(fresh()).models == {
        "writer": HAIKU,
        "judge": HAIKU,
        "cheap": HAIKU,
        "verify": HAIKU,
        "vision": VISION,
        "orchestrator": GLM,
    }


@pytest.mark.parametrize(
    ("env", "attr", "value"),
    [
        ("VS_OPENROUTER_MODEL", "openrouter_model", "openai/gpt-x"),
        ("VS_RESEARCH_MODEL", "research_model", "openai/research-x"),
        ("VS_RESEARCH_VERIFY_MODEL", "research_verify_model", "openai/verify-x"),
        ("VS_DIRECTOR_WRITER_MODEL", "director_writer_model", "openai/writer-x"),
        ("VS_DIRECTOR_JUDGE_MODEL", "director_judge_model", "openai/judge-x"),
        ("VS_DIRECTOR_CHEAP_MODEL", "director_cheap_model", "openai/cheap-x"),
        ("VS_DIRECTOR_VISION_MODEL", "director_vision_model", "openai/vision-x"),
        ("VS_ORCHESTRATOR_MODEL", "orchestrator_model", "deepseek/deepseek-4.1"),
    ],
)
def test_env_override_wins_for_every_role(monkeypatch, env, attr, value):
    monkeypatch.setenv(env, value)
    assert getattr(fresh(), attr) == value


@pytest.mark.parametrize(
    ("env", "role"),
    [
        ("VS_DIRECTOR_WRITER_MODEL", "writer"),
        ("VS_DIRECTOR_JUDGE_MODEL", "judge"),
        ("VS_DIRECTOR_CHEAP_MODEL", "cheap"),
        ("VS_ORCHESTRATOR_MODEL", "orchestrator"),
    ],
)
def test_env_override_reaches_the_director_role(monkeypatch, env, role):
    monkeypatch.setenv(env, "openai/override-x")
    assert config_from(fresh()).models[role] == "openai/override-x"


def test_the_director_verifier_follows_the_judge_unless_set():
    assert config_from(fresh(director_judge_model="x/judge")).models["verify"] == "x/judge"
    assert config_from(fresh(director_judge_model="x/judge", research_verify_model="x/v")).models["verify"] == "x/v"
