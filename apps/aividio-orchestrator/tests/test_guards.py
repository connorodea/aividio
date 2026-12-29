from datetime import UTC, datetime

import pytest

from lanes_mcp.guards import (
    DEFAULT_DEPLOY_PATTERNS,
    RULES_TEXT,
    Refused,
    check_budget,
    check_lane,
    check_litigation,
)
from lanes_mcp.schemas import Lane
from lanes_mcp.store import Store


def lane(**kw):
    base = dict(
        schema="aividio.lane/v1",
        id="x",
        goal="g",
        source="connor",
        approved="2026-11-06",
        runtime="vps",
        host="local",
        workdir="/tmp/x",
        command="echo hi",
    )
    base.update(kw)
    return Lane.model_validate(base)


@pytest.mark.parametrize("text", ["QuickLotz intake", "quickbidz", "BuyLotz", "ssh hetznerQL", "qbidz"])
def test_litigation_terms_refused(text):
    with pytest.raises(Refused, match="litigation"):
        check_litigation("ok", text)


def test_rules_text_itself_would_be_refused():
    # The orchestrator appends RULES_TEXT after the check; prompt files must never carry it.
    with pytest.raises(Refused):
        check_litigation(RULES_TEXT)


def test_clean_lane_passes(tmp_path):
    check_lane(lane(), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "PAUSE")


def test_unapproved_lane_refused(tmp_path):
    with pytest.raises(Refused, match="approved"):
        check_lane(
            lane(approved=None), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "P"
        )


def test_pause_file_refuses(tmp_path):
    (tmp_path / "PAUSE").touch()
    with pytest.raises(Refused, match="paused"):
        check_lane(lane(), None, deploy_patterns=DEFAULT_DEPLOY_PATTERNS, pause_file=tmp_path / "PAUSE")


def test_deploy_command_needs_rule(tmp_path):
    with pytest.raises(Refused, match="deploy_rule"):
        check_lane(
            lane(command="scripts/release.sh 0.6.0"),
            None,
            deploy_patterns=DEFAULT_DEPLOY_PATTERNS,
            pause_file=tmp_path / "P",
        )
    check_lane(
        lane(command="scripts/release.sh 0.6.0", deploy_rule="DEC-0008"),
        None,
        deploy_patterns=DEFAULT_DEPLOY_PATTERNS,
        pause_file=tmp_path / "P",
    )


def test_deploy_in_prompt_text_needs_rule(tmp_path):
    with pytest.raises(Refused):
        check_lane(
            lane(),
            "then run vs-deploy.sh",
            deploy_patterns=DEFAULT_DEPLOY_PATTERNS,
            pause_file=tmp_path / "P",
        )


def test_budget_lane_cap_and_runtime_cap(tmp_path):
    s = Store(tmp_path / "s.db")
    now = datetime(2026, 11, 20, tzinfo=UTC)
    s.add_spend("x", "vps", 19.0, ts=now.timestamp())
    check_budget(s, lane(budget_usd_month=20), {"vps": 100}, now=now)
    s.add_spend("x", "vps", 1.0, ts=now.timestamp())
    with pytest.raises(Refused, match="lane budget"):
        check_budget(s, lane(budget_usd_month=20), {"vps": 100}, now=now)
    with pytest.raises(Refused, match="runtime budget"):
        check_budget(s, lane(id="y", budget_usd_month=50), {"vps": 20}, now=now)
