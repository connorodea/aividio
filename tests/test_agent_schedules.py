"""Agent schedules: real Postgres, the real SDK on a scripted transport, no worker process (see the module's tick)."""

import threading
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from tests.test_agent import agent_on, model, text, tool_use  # noqa: F401
from video_studio.agent import schedules
from video_studio.config import get_settings
from video_studio.db import AgentConversation, AgentLedgerEntry, AgentOccurrence, AgentRun, AgentSchedule, session_scope

DAILY = {"name": "Daily", "prompt": "Make a video about tides", "cron": "0 9 * * *", "time_zone": "America/Denver"}


def _utc(*parts) -> datetime:
    return datetime(*parts, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _only_own_schedules(request):
    """Dispatch and recover read every tenant's rows; tests that make schedules start with no one else's in reach."""
    if "client" in request.fixturenames:
        request.getfixturevalue("only_own_schedules")


def _create(client, h, **changes) -> dict:
    response = client.post("/v1/agent/schedules", json={**DAILY, **changes}, headers=h)
    assert response.status_code == 201, response.text
    return response.json()


def _make_due(schedule_id, ago_seconds: int = 10) -> datetime:
    when = datetime.now(UTC) - timedelta(seconds=ago_seconds)
    with session_scope() as db:
        db.get(AgentSchedule, uuid.UUID(schedule_id)).next_run_at = when
    return when


def _occurrences(schedule_id) -> list[AgentOccurrence]:
    with session_scope() as db:
        rows = db.execute(
            select(AgentOccurrence)
            .where(AgentOccurrence.schedule_id == uuid.UUID(schedule_id))
            .order_by(AgentOccurrence.scheduled_for)
        ).scalars()
        rows = list(rows)
        db.expunge_all()
    return rows


def _schedule(schedule_id) -> AgentSchedule:
    with session_scope() as db:
        row = db.get(AgentSchedule, uuid.UUID(schedule_id))
        db.expunge(row)
    return row


def _jobs(client, h) -> list:
    return client.get("/v1/jobs", headers=h).json()


def _own(schedule_id, ids) -> list[uuid.UUID]:
    """Only this schedule's occurrences: dispatch_due and recover sweep every tenant, and the shard DB is shared. Every
    id sent, whoever owns it, must name an occurrence that is still queued (dispatch and resend only send those)."""
    with session_scope() as db:
        queued = set(
            db.scalars(
                select(AgentOccurrence.id).where(AgentOccurrence.id.in_(ids), AgentOccurrence.status == "queued")
            )
        )
    assert set(ids) <= queued, f"sent ids that are not queued occurrences: {set(ids) - queued}"
    own = {o.id for o in _occurrences(schedule_id)}
    return [i for i in ids if i in own]


def _dispatch(schedule_id) -> list[uuid.UUID]:
    """This schedule's due occurrences sent this call."""
    sent: list[uuid.UUID] = []
    schedules.dispatch_due(get_settings(), sent.append)
    return _own(schedule_id, sent)


def _all_lost() -> int:
    with session_scope() as db:
        return db.scalar(select(func.count()).select_from(AgentOccurrence).where(AgentOccurrence.status == "lost"))


def _recover(schedule_id, now: datetime | None = None) -> tuple[int, list[uuid.UUID]]:
    """This schedule's occurrences closed as lost, and its occurrences sent again, by one recover() pass. The pass's own
    return value must equal every occurrence it closed, whoever owns them."""
    lost_before, all_before = sum(o.status == "lost" for o in _occurrences(schedule_id)), _all_lost()
    sent: list[uuid.UUID] = []
    closed = schedules.recover(get_settings(), sent.append, now)
    assert closed == _all_lost() - all_before
    lost = sum(o.status == "lost" for o in _occurrences(schedule_id)) - lost_before
    return lost, _own(schedule_id, sent)


# Times


@pytest.mark.parametrize(
    ("cron", "zone", "after", "expected"),
    [
        ("0 9 * * *", "America/Denver", _utc(2026, 7, 1, 12), _utc(2026, 7, 1, 15)),  # MDT, UTC-6
        ("0 9 * * *", "America/Denver", _utc(2026, 7, 1, 15), _utc(2026, 7, 2, 15)),  # strictly after
        ("0 9 * * *", "America/Denver", _utc(2026, 12, 1, 12), _utc(2026, 12, 1, 16)),  # MST, UTC-7
        ("30 8 * * 1", "UTC", _utc(2026, 11, 1, 0), _utc(2026, 11, 2, 8, 30)),  # 2 Nov 2026 is a Monday
        ("0 0 29 2 *", "UTC", _utc(2026, 3, 1), _utc(2028, 2, 29)),
        ("0 9 * * *", "Asia/Tokyo", _utc(2026, 7, 1, 1), _utc(2026, 7, 2, 0)),  # local date differs from UTC
    ],
)
def test_next_after(cron, zone, after, expected):
    assert schedules.next_after(schedules.parse_cron(cron), ZoneInfo(zone), after) == expected


def test_a_time_the_clock_skips_runs_once_an_hour_later():
    # 14 March 2027, 02:00 to 03:00 does not exist in Denver.
    cron, zone = schedules.parse_cron("30 2 * * *"), ZoneInfo("America/Denver")
    first = schedules.next_after(cron, zone, _utc(2027, 3, 14, 0))
    assert first == _utc(2027, 3, 14, 9, 30)  # 03:30 MDT
    assert schedules.next_after(cron, zone, first) == _utc(2027, 3, 15, 8, 30)  # 02:30 MDT


def test_a_time_the_clock_repeats_runs_once():
    # 7 November 2027, 01:00 to 02:00 happens twice in Denver.
    cron, zone = schedules.parse_cron("30 1 * * *"), ZoneInfo("America/Denver")
    first = schedules.next_after(cron, zone, _utc(2027, 11, 7, 0))
    assert first == _utc(2027, 11, 7, 7, 30)  # the first 01:30, MDT
    assert schedules.next_after(cron, zone, first) == _utc(2027, 11, 8, 8, 30)  # next day, MST


def test_times_always_move_forward_across_a_year_of_clock_changes():
    cron, zone = schedules.parse_cron("0,30 * * * *"), ZoneInfo("America/Denver")
    moment = _utc(2027, 1, 1)
    for _ in range(366 * 48):
        following = schedules.next_after(cron, zone, moment)
        assert following > moment
        assert following - moment <= timedelta(hours=2)
        moment = following


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"cron": "not a cron"}, "five fields"),
        ({"cron": "99 * * * *"}, "not valid"),
        ({"cron": "a b c d e"}, "not valid"),
        ({"cron": "0 9 31 2 *"}, "never runs"),
        ({"cron": "*/5 * * * *"}, "too often"),
        ({"cron": "0,1 9 * * *"}, "too often"),
        ({"time_zone": "Mars/Olympus"}, "IANA"),
        ({"time_zone": "America"}, "IANA"),
        ({"time_zone": "../../etc/passwd"}, "IANA"),
        ({"granted_tools": ["delete_everything"]}, "choose from"),
        ({"granted_tools": ["create_schedule"]}, "choose from"),
        ({"granted_tools": ["resume_schedule"]}, "choose from"),
    ],
)
def test_bad_schedules_are_refused(client, make_tenant, agent_on, changes, words):  # noqa: F811
    _, h = make_tenant()
    response = client.post("/v1/agent/schedules", json={**DAILY, **changes}, headers=h)
    assert response.status_code == 422
    assert words in response.json()["detail"]


# Off by default


def test_off_by_default_nothing_is_stored_or_dispatched(client, make_tenant, monkeypatch):
    monkeypatch.delenv("VS_AGENT_ENABLED", raising=False)
    monkeypatch.delenv("VS_ANTHROPIC_API_KEY", raising=False)
    get_settings.cache_clear()
    tenant, h = make_tenant()
    assert client.post("/v1/agent/schedules", json=DAILY, headers=h).status_code == 503
    with session_scope() as db:
        db.add(
            AgentSchedule(
                tenant_id=uuid.UUID(tenant),
                name="left over",
                prompt="x",
                cron="0 9 * * *",
                time_zone="UTC",
                missed_policy="skip",
                next_run_at=datetime.now(UTC) - timedelta(days=1),
            )
        )
    sent: list[uuid.UUID] = []
    schedules.tick(get_settings(), sent.append)
    assert sent == []
    with session_scope() as db:
        assert db.scalar(select(AgentOccurrence.id).where(AgentOccurrence.tenant_id == uuid.UUID(tenant))) is None
        row = db.execute(select(AgentSchedule).where(AgentSchedule.tenant_id == uuid.UUID(tenant))).scalar_one()
    get_settings.cache_clear()
    # Pause and cancel still work while the agent is off.
    assert client.post(f"/v1/agent/schedules/{row.id}/pause", headers=h).json()["status"] == "paused"
    assert client.post(f"/v1/agent/schedules/{row.id}/resume", headers=h).status_code == 503
    assert client.post(f"/v1/agent/schedules/{row.id}/cancel", headers=h).json()["status"] == "cancelled"


# Isolation and limits


def test_other_tenant_cannot_see_or_control_a_schedule(client, make_tenant, agent_on):  # noqa: F811
    _, a = make_tenant("a")
    _, b = make_tenant("b")
    created = _create(client, a)
    assert client.get("/v1/agent/schedules", headers=b).json() == []
    assert client.get(f"/v1/agent/schedules/{created['id']}", headers=b).status_code == 404
    assert client.get(f"/v1/agent/schedules/{created['id']}/occurrences", headers=b).status_code == 404
    for action in ("pause", "resume", "cancel"):
        assert client.post(f"/v1/agent/schedules/{created['id']}/{action}", headers=b).status_code == 404
    assert client.get(f"/v1/agent/schedules/{created['id']}", headers=a).json()["status"] == "active"


def test_a_tenant_has_a_limit_on_schedules(client, make_tenant, agent_on):  # noqa: F811
    agent_on.setenv("VS_AGENT_SCHEDULE_MAX_PER_TENANT", "2")
    get_settings.cache_clear()
    _, h = make_tenant()
    first = _create(client, h)
    _create(client, h)
    assert client.post("/v1/agent/schedules", json=DAILY, headers=h).status_code == 409
    client.post(f"/v1/agent/schedules/{first['id']}/cancel", headers=h)
    _create(client, h)


# Dispatch


def test_competing_dispatchers_make_one_occurrence(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    sent: list[uuid.UUID] = []
    barrier = threading.Barrier(8)

    def compete() -> None:
        barrier.wait()
        schedules.dispatch_due(get_settings(), sent.append)

    threads = [threading.Thread(target=compete) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_occurrences(created["id"])) == 1
    assert _own(created["id"], sent) == [_occurrences(created["id"])[0].id]
    assert _schedule(created["id"]).next_run_at > datetime.now(UTC)


def test_one_time_can_only_ever_have_one_occurrence(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    when = _make_due(created["id"])
    assert len(_dispatch(created["id"])) == 1
    with session_scope() as db:
        db.get(AgentSchedule, uuid.UUID(created["id"])).next_run_at = when
        db.execute(
            AgentOccurrence.__table__.update()
            .where(AgentOccurrence.schedule_id == uuid.UUID(created["id"]))
            .values(status="succeeded")
        )
    assert _dispatch(created["id"]) == []  # the same time again: the key refuses it
    assert len(_occurrences(created["id"])) == 1


def test_a_run_makes_a_real_job_in_a_new_conversation_with_the_schedules_grants(client, make_tenant, model):  # noqa: F811
    script = model(
        tool_use("create_job", {"topic": "How tides work"}),
        text("Started."),
        tool_use("create_job", {"topic": "How tides work"}),
        text("Started again."),
    )
    tenant, h = make_tenant()
    created = _create(client, h, granted_tools=["cancel_job"])
    settings = get_settings()
    first = _make_due(created["id"])
    [occurrence_id] = _dispatch(created["id"])
    assert schedules.run_occurrence(settings, occurrence_id) == "succeeded"
    assert _occurrences(created["id"])[0].status == "succeeded"
    assert _occurrences(created["id"])[0].scheduled_for == first
    # Each time starts clean, so a schedule's prompt cannot grow into a costlier one.
    with session_scope() as db:
        db.get(AgentSchedule, uuid.UUID(created["id"])).next_run_at = datetime.now(UTC) - timedelta(seconds=5)
    [second_id] = _dispatch(created["id"])
    schedules.run_occurrence(settings, second_id)
    assert len(script.requests[2]["messages"]) == 1
    conversations = {o.conversation_id for o in _occurrences(created["id"])}
    assert len(conversations) == 2
    with session_scope() as db:
        for conversation_id in conversations:
            conversation = db.get(AgentConversation, conversation_id)
            assert conversation.granted_tools == ["cancel_job"]
            assert str(conversation.tenant_id) == tenant
    assert len(_jobs(client, h)) == 2
    listed = client.get(f"/v1/agent/schedules/{created['id']}/occurrences", headers=h).json()
    assert [o["status"] for o in listed] == ["succeeded", "succeeded"]
    assert all(o["run_id"] for o in listed)


def test_a_redelivered_message_does_nothing(client, make_tenant, model):  # noqa: F811
    script = model(text("Done."))
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    [occurrence_id] = _dispatch(created["id"])
    settings = get_settings()
    assert schedules.run_occurrence(settings, occurrence_id) == "succeeded"
    assert schedules.run_occurrence(settings, occurrence_id) == "not run"
    assert len(script.requests) == 1


def test_a_previous_occurrence_still_open_skips_this_one(client, make_tenant, model):  # noqa: F811
    script = model()
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"], 20)
    assert len(_dispatch(created["id"])) == 1
    _make_due(created["id"], 5)
    assert _dispatch(created["id"]) == []
    assert [o.status for o in _occurrences(created["id"])] == ["queued", "skipped"]
    assert script.requests == []


def test_missed_time_with_skip_makes_no_run(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"], 7200)
    assert _dispatch(created["id"]) == []
    [occurrence] = _occurrences(created["id"])
    assert occurrence.status == "missed"
    assert _schedule(created["id"]).next_run_at > datetime.now(UTC)


def test_missed_times_with_run_once_make_one_run(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h, missed_policy="run_once")
    _make_due(created["id"], 7 * 86400)
    assert len(_dispatch(created["id"])) == 1
    assert _dispatch(created["id"]) == []
    [occurrence] = _occurrences(created["id"])
    assert occurrence.status == "queued"
    assert "late" in occurrence.detail


# Pause and cancel


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_pause_and_cancel_stop_dispatch_and_what_is_queued(client, make_tenant, model, action):  # noqa: F811
    script = model()
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    assert client.post(f"/v1/agent/schedules/{created['id']}/{action}", headers=h).status_code == 200
    assert schedules.run_occurrence(get_settings(), queued) == "not run"
    assert _occurrences(created["id"])[0].status == "cancelled"
    assert script.requests == []
    with session_scope() as db:
        db.get(AgentSchedule, uuid.UUID(created["id"])).next_run_at = datetime.now(UTC) - timedelta(seconds=5)
    assert _dispatch(created["id"]) == []
    assert len(_occurrences(created["id"])) == 1


def test_resume_starts_from_the_next_time_and_makes_nothing_up(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    client.post(f"/v1/agent/schedules/{created['id']}/pause", headers=h)
    _make_due(created["id"], 86400)
    resumed = client.post(f"/v1/agent/schedules/{created['id']}/resume", headers=h).json()
    assert resumed["status"] == "active"
    assert datetime.fromisoformat(resumed["next_run_at"]) > datetime.now(UTC)
    assert _dispatch(created["id"]) == []


def test_a_cancelled_schedule_stays_cancelled(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    client.post(f"/v1/agent/schedules/{created['id']}/cancel", headers=h)
    for action in ("pause", "resume"):
        assert client.post(f"/v1/agent/schedules/{created['id']}/{action}", headers=h).status_code == 409


# Recovery


def _age_lease(schedule_id) -> None:
    with session_scope() as db:
        db.execute(
            AgentOccurrence.__table__.update()
            .where(AgentOccurrence.schedule_id == uuid.UUID(schedule_id))
            .values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )


def test_a_lost_message_is_sent_again_then_given_up_on(client, make_tenant, agent_on):  # noqa: F811
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    for expected_sends in (2, 3):
        _age_lease(created["id"])
        assert _recover(created["id"]) == (0, [queued])
        assert _occurrences(created["id"])[0].sends == expected_sends
    _age_lease(created["id"])
    assert _recover(created["id"]) == (1, [])
    [occurrence] = _occurrences(created["id"])
    assert occurrence.status == "lost"
    assert "no worker" in occurrence.detail
    assert _schedule(created["id"]).consecutive_failures == 1


def test_a_run_that_lost_its_worker_is_closed_and_never_run_again(client, make_tenant, model):  # noqa: F811
    script = model()
    tenant, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    settings = get_settings()
    # The worker dies after starting the run, before any answer.
    work = schedules._claim(settings, queued)
    run_id = schedules.runner.start_run(settings, uuid.UUID(tenant), work["conversation_id"], work["prompt"])
    with session_scope() as db:
        db.get(AgentOccurrence, queued).run_id = run_id
    assert _recover(created["id"]) == (0, [])  # lease ok; a started run must not be sent again
    _age_lease(created["id"])
    assert _recover(created["id"]) == (1, [])
    [occurrence] = _occurrences(created["id"])
    assert occurrence.status == "lost"
    assert "may have started paid work" in occurrence.detail
    with session_scope() as db:
        assert db.get(AgentRun, run_id).status == "failed"
    assert schedules.run_occurrence(settings, queued) == "not run"
    assert script.requests == []
    # A later worker that was only slow cannot overwrite the outcome.
    schedules._finish(settings, queued, uuid.UUID(created["id"]), "succeeded", "end_turn")
    assert _occurrences(created["id"])[0].status == "lost"


def test_the_schedule_goes_on_after_a_lost_run(client, make_tenant, model):  # noqa: F811
    model(text("Done."))
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"], 30)
    [queued] = _dispatch(created["id"])
    schedules._claim(get_settings(), queued)
    _age_lease(created["id"])
    _recover(created["id"])
    _make_due(created["id"], 5)
    [following] = _dispatch(created["id"])
    assert schedules.run_occurrence(get_settings(), following) == "succeeded"
    assert _schedule(created["id"]).consecutive_failures == 0


# Spending


def test_an_empty_budget_pauses_the_schedule_with_its_reason_and_makes_no_call(client, make_tenant, model, agent_on):  # noqa: F811
    script = model()
    agent_on.setenv("VS_AGENT_MONTHLY_BUDGET_USD", "0.000001")
    get_settings.cache_clear()
    _, h = make_tenant()
    created = _create(client, h)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    assert schedules.run_occurrence(get_settings(), queued) == "stopped"
    assert script.requests == []
    row = client.get(f"/v1/agent/schedules/{created['id']}", headers=h).json()
    assert row["status"] == "paused"
    assert "spending limit" in row["pause_reason"]
    # Pausing again keeps the reason; resuming clears it.
    assert (
        "spending limit" in client.post(f"/v1/agent/schedules/{created['id']}/pause", headers=h).json()["pause_reason"]
    )


def test_repeated_failures_pause_the_schedule(client, make_tenant, model):  # noqa: F811
    from tests.test_agent import _error

    model(_error(500), _error(500), _error(500))
    _, h = make_tenant()
    created = _create(client, h)
    for i in range(3):
        assert _schedule(created["id"]).status == "active", i
        _make_due(created["id"], 5 + (3 - i))
        [queued] = _dispatch(created["id"])
        assert schedules.run_occurrence(get_settings(), queued) == "failed"
    row = _schedule(created["id"])
    assert row.status == "paused"
    assert "3 occurrences" in row.pause_reason


def test_a_schedules_limits_only_lower_the_servers(client, make_tenant, model):  # noqa: F811
    model(tool_use("create_job", {"topic": "How tides work"}), text("I could not."))
    _, h = make_tenant()
    created = _create(client, h, max_paid_actions=0, max_usd_per_run=999)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    settings = get_settings()
    capped = schedules._capped(settings, 999, 999)
    assert capped.agent_max_usd_per_run == settings.agent_max_usd_per_run
    assert capped.agent_max_paid_actions_per_run == settings.agent_max_paid_actions_per_run
    schedules.run_occurrence(settings, queued)
    assert _jobs(client, h) == []


def test_a_low_spending_limit_stops_the_run_before_a_call(client, make_tenant, model):  # noqa: F811
    script = model()
    tenant, h = make_tenant()
    created = _create(client, h, max_usd_per_run=0.000001)
    _make_due(created["id"])
    [queued] = _dispatch(created["id"])
    assert schedules.run_occurrence(get_settings(), queued) == "stopped"
    assert script.requests == []
    with session_scope() as db:
        assert db.scalar(select(AgentLedgerEntry.id).where(AgentLedgerEntry.tenant_id == uuid.UUID(tenant))) is None


# The agent's own tools


def _tool(client, h, *script_items, install):
    install(*script_items)
    conversation = client.post("/v1/agent/conversations", json={}, headers=h).json()["id"]
    response = client.post(f"/v1/agent/conversations/{conversation}/messages", json={"text": "go"}, headers=h)
    assert response.status_code == 200, response.text
    return conversation


NEW = {"name": "n", "prompt": "p", "cron": "0 9 * * *", "time_zone": "UTC"}


def test_the_model_cannot_make_a_schedule_without_a_grant(client, make_tenant, model):  # noqa: F811
    _, h = make_tenant()
    _tool(client, h, tool_use("create_schedule", NEW), text("I need permission."), install=model)
    assert client.get("/v1/agent/schedules", headers=h).json() == []


def test_a_granted_model_can_make_a_schedule_but_cannot_give_it_grants(client, make_tenant, model):  # noqa: F811
    model(
        tool_use("create_schedule", {**NEW, "granted_tools": ["cancel_job"]}, id_="toolu_a"),
        tool_use("create_schedule", NEW, id_="toolu_b"),
        text("Done."),
    )
    _, h = make_tenant()
    conversation = client.post("/v1/agent/conversations", json={}, headers=h).json()["id"]
    assert (
        client.put(
            f"/v1/agent/conversations/{conversation}/grants", json={"tools": ["create_schedule"]}, headers=h
        ).status_code
        == 200
    )
    response = client.post(f"/v1/agent/conversations/{conversation}/messages", json={"text": "go"}, headers=h)
    assert response.status_code == 200
    [schedule] = client.get("/v1/agent/schedules", headers=h).json()
    assert schedule["granted_tools"] == []


def test_the_model_can_pause_without_a_grant_but_only_its_own_tenants(client, make_tenant, model):  # noqa: F811
    _, a = make_tenant("a")
    _, b = make_tenant("b")
    mine, theirs = _create(client, a), _create(client, b)
    _tool(
        client,
        a,
        tool_use("pause_schedule", {"schedule_id": mine["id"]}, id_="toolu_a"),
        tool_use("pause_schedule", {"schedule_id": theirs["id"]}, id_="toolu_b"),
        tool_use("cancel_schedule", {"schedule_id": mine["id"]}, id_="toolu_c"),
        text("Done."),
        install=model,
    )
    assert client.get(f"/v1/agent/schedules/{mine['id']}", headers=a).json()["status"] == "paused"
    assert client.get(f"/v1/agent/schedules/{theirs['id']}", headers=b).json()["status"] == "active"
