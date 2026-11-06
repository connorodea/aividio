import json

import pytest

from lanes_mcp.kanban import Kanban, KanbanError
from lanes_mcp.schemas import Lane
from tests.fakes import FakeRunner

LANE = Lane.model_validate(
    dict(
        schema="aividio.lane/v1",
        id="smoke",
        goal="g",
        source="connor",
        approved="2026-11-06",
        runtime="vps",
        host="local",
        workdir="/tmp/s",
        command="sleep 1",
        max_runtime_h=1,
        max_retries=2,
    )
)


def test_ensure_creates_with_idempotency_key():
    r = FakeRunner().on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    assert Kanban(r).ensure(LANE) == "t_1"
    argv = r.calls[0]
    assert argv[:3] == ["hermes", "kanban", "create"]
    assert argv[argv.index("--idempotency-key") + 1] == "smoke"
    assert argv[argv.index("--completion-contract") + 1] == "local-only"
    assert argv[argv.index("--max-runtime") + 1] == "3600"
    assert "--assignee" not in argv


def test_ensure_floors_max_retries_at_one():
    # Hermes rejects --max-retries 0; a lane with max_retries 0 (no relaunch) still needs a valid task.
    r = FakeRunner().on("kanban create", stdout=json.dumps({"id": "t_1", "status": "ready"}))
    Kanban(r).ensure(LANE.model_copy(update={"max_retries": 0}))
    argv = r.calls[0]
    assert argv[argv.index("--max-retries") + 1] == "1"


def test_board_flag_goes_before_subcommand():
    r = FakeRunner().on("kanban", stdout="[]")
    Kanban(r, board="lanes").list()
    assert r.calls[0][:4] == ["hermes", "kanban", "--board", "lanes"]


def test_claim_comment_block_complete_argv():
    r = FakeRunner()
    k = Kanban(r)
    k.claim("t_1", ttl=1800)
    k.comment("t_1", "hello there")
    k.block("t_1", "mac unreachable")
    k.unblock("t_1")
    k.complete("t_1", "LIVE: done")
    k.heartbeat("t_1", "alive")
    assert r.joined() == [
        "hermes kanban claim --ttl 1800 t_1",
        "hermes kanban comment t_1 hello there",
        "hermes kanban block --kind needs_input t_1 mac unreachable",
        "hermes kanban unblock t_1",
        "hermes kanban complete --summary LIVE: done t_1",
        "hermes kanban heartbeat --note alive t_1",
    ]


def test_get_returns_task():
    r = FakeRunner().on("kanban show", stdout=json.dumps({"task": {"id": "t_1", "status": "running"}}))
    assert Kanban(r).get("t_1")["status"] == "running"


def test_error_raises():
    r = FakeRunner().on("kanban claim", code=1, stderr="no such task")
    with pytest.raises(KanbanError, match="no such task"):
        Kanban(r).claim("t_9")
