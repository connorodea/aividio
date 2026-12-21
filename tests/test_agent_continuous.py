"""Continuous schedules and owner alerts: real Postgres, the real SDK on a scripted transport, no worker process."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from tests.test_agent import _error, agent_on, model, text, tool_use  # noqa: F401
from tests.test_agent_schedules import _dispatch, _jobs, _occurrences, _recover, _schedule
from video_studio.agent import schedules
from video_studio.config import get_settings
from video_studio.db import AgentLedgerEntry, AgentSchedule, session_scope

BODY = {"name": "Series", "prompt": "Make the next video", "mode": "continuous", "delay_seconds": 600, "max_runs": 3}


@pytest.fixture(autouse=True)
def _no_due_schedule_left_behind(request):
    """Dispatch reads every tenant's schedules, and a continuous schedule is due as soon as it exists."""
    if "client" in request.fixturenames:
        request.getfixturevalue("only_own_schedules")
    yield
    with session_scope() as db:
        db.execute(update(AgentSchedule).values(status="cancelled", next_run_at=None))


def _create(client, h, **changes) -> dict:
    response = client.post("/v1/agent/schedules", json={**BODY, **changes}, headers=h)
    assert response.status_code == 201, response.text
    return response.json()


def _due(schedule_id) -> None:
    with session_scope() as db:
        db.get(AgentSchedule, uuid.UUID(schedule_id)).next_run_at = datetime.now(UTC) - timedelta(seconds=1)


def _run_next(schedule_id) -> str:
    _due(schedule_id)
    [occurrence_id] = _dispatch(schedule_id)
    return schedules.run_occurrence(get_settings(), occurrence_id)


def _alerts(client, h, **params) -> list:
    return client.get("/v1/agent/alerts", params=params, headers=h).json()


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"delay_seconds": 299}, "at least 300"),
        ({"max_runs": 101}, "at most 100"),
        ({"max_runs": None}, "needs delay_seconds and max_runs"),
        ({"delay_seconds": None}, "needs delay_seconds and max_runs"),
        ({"cron": "0 9 * * *"}, "only for mode cron"),
        ({"time_zone": "UTC"}, "only for mode cron"),
        ({"mode": "cron"}, "needs cron and time_zone"),
        ({"mode": "cron", "cron": "0 9 * * *", "time_zone": "UTC"}, "only for mode continuous"),
    ],
)
def test_bad_continuous_schedules_are_refused(client, make_tenant, agent_on, changes, words):  # noqa: F811
    _, h = make_tenant()
    response = client.post("/v1/agent/schedules", json={**BODY, **changes}, headers=h)
    assert response.status_code == 422
    assert words in response.text
    assert client.get("/v1/agent/schedules", headers=h).json() == []


def test_off_by_default_nothing_is_stored(client, make_tenant):
    _, h = make_tenant()
    assert client.post("/v1/agent/schedules", json=BODY, headers=h).status_code == 503
    assert client.get("/v1/agent/schedules", headers=h).json() == []


def test_it_runs_at_once_then_waits_the_delay_and_stops_at_max_runs(client, make_tenant, model):  # noqa: F811
    script = model(*[item for _ in range(2) for item in (tool_use("create_job", {"topic": "Tides"}), text("Started."))])
    _, h = make_tenant()
    created = _create(client, h, max_runs=2)
    assert created["mode"] == "continuous" and created["cron"] == ""
    # No forced due time: a new schedule is due on the next pass.
    [first] = _dispatch(created["id"])
    assert _schedule(created["id"]).next_run_at is None
    assert _dispatch(created["id"]) == []  # while a run is open there is no next time
    before = datetime.now(UTC)
    assert schedules.run_occurrence(get_settings(), first) == "succeeded"
    after = datetime.now(UTC)
    row = _schedule(created["id"])
    assert row.runs_done == 1 and row.status == "active"
    assert before + timedelta(seconds=600) <= row.next_run_at <= after + timedelta(seconds=600)
    assert _dispatch(created["id"]) == []  # the delay has not passed
    assert _run_next(created["id"]) == "succeeded"
    row = _schedule(created["id"])
    assert (row.status, row.runs_done, row.next_run_at) == ("finished", 2, None)
    assert len(_jobs(client, h)) == 2
    assert len(script.requests) == 4
    assert _dispatch(created["id"]) == []
    assert [a["reason"] for a in _alerts(client, h)] == ["it finished all 2 runs"]


def test_a_finished_schedule_is_final_and_frees_its_place(client, make_tenant, model, monkeypatch):  # noqa: F811
    model(text("Done."))
    monkeypatch.setenv("VS_AGENT_SCHEDULE_MAX_PER_TENANT", "1")
    get_settings.cache_clear()
    _, h = make_tenant()
    created = _create(client, h, max_runs=1)
    assert client.post("/v1/agent/schedules", json=BODY, headers=h).status_code == 409
    assert _run_next(created["id"]) == "succeeded"
    for action in ("pause", "resume"):
        response = client.post(f"/v1/agent/schedules/{created['id']}/{action}", headers=h)
        assert response.status_code == 409 and "finished" in response.text
    assert client.post("/v1/agent/schedules", json=BODY, headers=h).status_code == 201


def test_failures_double_the_wait_then_pause_with_an_alert(client, make_tenant, model):  # noqa: F811
    model(*[_error(400, "invalid_request_error") for _ in range(3)])
    _, h = make_tenant()
    created = _create(client, h, max_runs=50)
    delays = []
    for _ in range(2):
        before = datetime.now(UTC)
        assert _run_next(created["id"]) != "succeeded"
        delays.append((_schedule(created["id"]).next_run_at - before).total_seconds())
    assert 1190 < delays[0] < 1210 and 2390 < delays[1] < 2410
    assert _run_next(created["id"]) != "succeeded"
    row = _schedule(created["id"])
    assert row.status == "paused" and row.next_run_at is None and "3 occurrences" in row.pause_reason
    [alert] = _alerts(client, h, unread="true")
    assert alert["schedule_name"] == "Series" and "3 occurrences" in alert["reason"]


def test_the_wait_never_passes_the_ceiling(client, make_tenant, agent_on, monkeypatch):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    row = _schedule(created["id"])
    row.consecutive_failures = 500
    assert schedules.retry_delay(get_settings(), row) == timedelta(seconds=21600)
    row.delay_seconds = 90000  # a delay the user chose above the ceiling is still honoured
    assert schedules.retry_delay(get_settings(), row) == timedelta(seconds=90000)


def test_a_depleted_budget_pauses_at_once_with_no_call_and_an_alert(client, make_tenant, model, agent_on):  # noqa: F811
    script = model(text("never"))
    tenant, h = make_tenant()
    created = _create(client, h)
    with session_scope() as db:
        db.add(
            AgentLedgerEntry(
                tenant_id=tenant,
                state="settled",
                model="claude-haiku-5-5",
                price_version="test",
                reserved_micros=0,
                actual_micros=999_000_000,
            )
        )
    assert _run_next(created["id"]) == "stopped"
    assert script.requests == []
    row = _schedule(created["id"])
    assert row.status == "paused" and "spending limit" in row.pause_reason
    assert "spending limit" in _alerts(client, h)[0]["reason"]


def test_the_agent_off_at_claim_does_not_strand_it_and_does_not_use_a_run(client, make_tenant, agent_on, monkeypatch):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    [occurrence_id] = _dispatch(created["id"])
    monkeypatch.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    assert schedules.run_occurrence(get_settings(), occurrence_id) == "not run"
    row = _schedule(created["id"])
    assert _occurrences(created["id"])[0].status == "skipped"
    assert row.runs_done == 0 and row.next_run_at is not None and row.status == "active"


def test_a_lost_worker_counts_as_a_run_and_it_goes_on_after_the_wait(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    [occurrence_id] = _dispatch(created["id"])
    assert schedules._claim(get_settings(), occurrence_id)
    later = datetime.now(UTC) + timedelta(days=1)
    assert _recover(created["id"], later) == (1, [])
    row = _schedule(created["id"])
    assert row.runs_done == 1 and row.consecutive_failures == 1 and row.next_run_at is not None
    assert _occurrences(created["id"])[0].status == "lost"


def test_pause_and_resume_during_a_run_keep_one_run_open(client, make_tenant, model):  # noqa: F811
    model(text("Done."), text("Done."))
    _, h = make_tenant()
    created = _create(client, h)
    [occurrence_id] = _dispatch(created["id"])
    url = f"/v1/agent/schedules/{created['id']}"
    assert client.post(f"{url}/pause", headers=h).json()["status"] == "paused"
    assert client.post(f"{url}/resume", headers=h).json()["status"] == "active"
    assert _schedule(created["id"]).next_run_at is not None
    _due(created["id"])
    assert _dispatch(created["id"]) == []  # the queued one is still open: no second, and no noise row
    assert len(_occurrences(created["id"])) == 1
    assert _schedule(created["id"]).next_run_at is None
    assert schedules.run_occurrence(get_settings(), occurrence_id) == "succeeded"
    assert _schedule(created["id"]).next_run_at is not None


def test_paused_at_the_end_of_a_run_stays_paused_until_resumed(client, make_tenant, model):  # noqa: F811
    model(text("Done."))
    _, h = make_tenant()
    created = _create(client, h)
    [occurrence_id] = _dispatch(created["id"])
    settings = get_settings()
    work = schedules._claim(settings, occurrence_id)
    assert work
    client.post(f"/v1/agent/schedules/{created['id']}/pause", headers=h)
    schedules._finish(settings, occurrence_id, work["schedule_id"], "succeeded", None)
    row = _schedule(created["id"])
    assert row.status == "paused" and row.next_run_at is None and row.runs_done == 1
    before = datetime.now(UTC)
    resumed = client.post(f"/v1/agent/schedules/{created['id']}/resume", headers=h).json()
    assert resumed["status"] == "active" and resumed["runs_done"] == 1
    assert timedelta(seconds=590) < datetime.fromisoformat(resumed["next_run_at"]) - before < timedelta(seconds=610)


def test_a_cron_pause_also_alerts_and_a_manual_pause_does_not(client, make_tenant, model):  # noqa: F811
    model(*[_error(400, "invalid_request_error") for _ in range(3)])
    _, h = make_tenant()
    cron = {"name": "C", "prompt": "p", "cron": "0 9 * * *", "time_zone": "UTC"}
    created = client.post("/v1/agent/schedules", json=cron, headers=h).json()
    client.post(f"/v1/agent/schedules/{created['id']}/pause", headers=h)
    assert _alerts(client, h) == []
    client.post(f"/v1/agent/schedules/{created['id']}/resume", headers=h)
    for _ in range(3):
        _run_next(created["id"])
    assert _schedule(created["id"]).status == "paused"
    assert len(_alerts(client, h)) == 1


def test_alerts_belong_to_one_tenant_and_mark_read_while_the_agent_is_off(client, make_tenant, model, monkeypatch):  # noqa: F811
    model(text("Done."))
    _, h = make_tenant()
    _, other = make_tenant()
    created = _create(client, h, max_runs=1)
    _run_next(created["id"])
    [alert] = _alerts(client, h, unread="true")
    assert _alerts(client, other) == []
    assert client.post(f"/v1/agent/alerts/{alert['id']}/read", headers=other).status_code == 404
    monkeypatch.setenv("VS_AGENT_ENABLED", "false")
    get_settings.cache_clear()
    response = client.post(f"/v1/agent/alerts/{alert['id']}/read", headers=h)
    assert response.status_code == 200 and response.json()["read_at"]
    assert _alerts(client, h, unread="true") == []
    assert len(_alerts(client, h)) == 1  # kept as history
    assert client.post(f"/v1/agent/alerts/{uuid.uuid4()}/read", headers=h).status_code == 404


def test_the_model_needs_a_grant_and_cannot_lift_the_limits(client, make_tenant, model):  # noqa: F811
    call = {"name": "S", "prompt": "p", "mode": "continuous", "delay_seconds": 10, "max_runs": 5}
    good = {**call, "delay_seconds": 600}
    script = model(
        tool_use("create_schedule", good), text("No."),
        tool_use("create_schedule", call), text("Too fast."),
        tool_use("create_schedule", good), text("Made."),
    )  # fmt: skip
    _, h = make_tenant()
    url = client.post("/v1/agent/conversations", json={}, headers=h).json()["id"]
    send = lambda: client.post(f"/v1/agent/conversations/{url}/messages", json={"text": "go"}, headers=h)  # noqa: E731
    assert send().status_code == 200
    assert client.get("/v1/agent/schedules", headers=h).json() == []
    client.put(f"/v1/agent/conversations/{url}/grants", json={"tools": ["create_schedule"]}, headers=h)
    assert send().status_code == 200
    assert client.get("/v1/agent/schedules", headers=h).json() == []
    assert send().status_code == 200
    [made] = client.get("/v1/agent/schedules", headers=h).json()
    assert made["mode"] == "continuous" and made["granted_tools"] == [] and made["max_runs"] == 5
    assert len(script.requests) == 6
