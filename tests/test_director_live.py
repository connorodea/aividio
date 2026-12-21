"""Opt-in live check of the director's planning and writing stages against OpenRouter (and Pexels when set).

Excluded by default (pyproject addopts). Run: uv run pytest -m live tests/test_director_live.py
Needs VS_OPENROUTER_API_KEY; costs about $0.15 (brief to shot list, no rendering).
"""

import pytest

from video_studio.config import Settings
from video_studio.director.runner import run_director
from video_studio.pipeline import build_director
from video_studio.templates import get_template

pytestmark = pytest.mark.live


def test_live_plan_to_shot_list(tmp_path):
    settings = Settings(script_provider="openrouter", pipeline="director", data_dir=tmp_path, research="off")
    if not settings.openrouter_api_key:
        pytest.skip("VS_OPENROUTER_API_KEY is not set")
    deps = build_director(settings, None)
    out = run_director(
        "Why cats always land on their feet",
        tmp_path / "job",
        deps,
        settings,
        template=get_template("bold"),
        max_duration_ms=60_000,
        until="shots",
    )
    stages = {s["id"]: s for s in out["stages"]}
    for s in ("brief", "angle", "outline", "script", "critic", "verify", "shots"):
        assert stages[s]["status"] == "passed", (s, stages[s]["problems"])
    assert stages["angle"]["score"] >= 7 and stages["critic"]["score"] >= 7.5
    assert out["cost_usd"] < settings.director_max_usd_per_job
