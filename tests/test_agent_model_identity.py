"""A provider response must identify exactly the model whose price the ledger will apply."""

import pytest

from tests.test_agent import _conversation, _ledger, _say, agent_on, model, text  # noqa: F401
from video_studio.config import get_settings


@pytest.mark.parametrize(
    ("priced", "returned", "state"),
    [
        ("openai/gpt-4o", "openai/gpt-4o-mini", "uncertain"),
        ("openai/gpt-4o", "openai/gpt-4o-2024-08-06", "uncertain"),
        ("openai/gpt-4o-2024-08-06", "openai/gpt-4o-2024-08-06", "settled"),
    ],
)
def test_sdk_response_has_the_exact_priced_model(client, make_tenant, agent_on, model, priced, returned, state):  # noqa: F811
    agent_on.setenv("VS_AGENT_PROVIDER", "openrouter")
    agent_on.setenv("VS_OPENROUTER_API_KEY", "scripted-test")
    agent_on.setenv("VS_AGENT_OPENROUTER_MODEL", priced)
    agent_on.setenv("VS_AGENT_OPENROUTER_PRICED_MODEL", priced)
    get_settings.cache_clear()
    _, headers = make_tenant()
    scripted = model(text("Reply", model=returned))
    result = _say(client, headers, _conversation(client, headers))
    assert scripted.requests[0]["model"] == priced
    [entry] = _ledger(result["run"]["id"])
    assert entry.state == state and entry.model == priced
    if state == "uncertain":
        assert entry.actual_micros is None and entry.reserved_micros > 0
        assert (result["run"]["status"], result["run"]["stop_reason"]) == ("failed", "unexpected_model")
        assert result["run"]["claude_usd"] == 0
    else:
        assert entry.actual_micros > 0 and result["run"]["status"] == "succeeded"
