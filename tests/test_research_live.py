"""Opt-in live check of the whole research stage against the real APIs and OpenRouter.

Excluded by default (pyproject addopts). Run: uv run pytest -m live tests/test_research_live.py
Needs VS_OPENROUTER_API_KEY; costs a few cents.
"""

import pytest

from video_studio.config import Settings
from video_studio.research import from_settings

pytestmark = pytest.mark.live


def test_live_research_on_cjc1295(tmp_path):
    settings = Settings(script_provider="openrouter", research="on", data_dir=tmp_path)
    if not settings.openrouter_api_key:
        pytest.skip("VS_OPENROUTER_API_KEY is not set")
    r = from_settings(settings)
    budget = r.budget()
    topic = "CJC-1295 and ipamorelin stack explained"
    decision = r.decide(topic, budget)
    assert decision.active and decision.entities.subjects
    sheet = r.fact_sheet(topic, decision.entities, budget)
    assert all(x.fda_status == "not_approved" for x in sheet.regulatory)
    result = r.script(topic, sheet, budget)
    text = " ".join(s.text for s in result.script.sentences).lower()
    assert "not an fda-approved" in text and "inject" not in text and "protocol" not in text
    assert budget.spent_usd < settings.research_max_usd_per_job
