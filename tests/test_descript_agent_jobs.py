# ruff: noqa: F811
"""Public job delivery against PostgreSQL and the native Anthropic SDK on an in-process scripted transport."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import and_, func, or_, select, update

from tests.test_agent import agent_on, model, text, tool_use  # noqa: F401
from video_studio import worker
from video_studio.agent import runner
from video_studio.config import get_settings
from video_studio.db import (
    AgentAction,
    AgentConversation,
    AgentLedgerEntry,
    AgentRun,
    Job,
    JobStatus,
    StudioEdit,
    StudioProject,
    session_scope,
    utcnow,
)
from video_studio.jobs import execute, requeue_lost

POST = "/v1/descript/jobs/agent"
JOBS = "/v1/descript/jobs"


def project(tenant, name="Interview"):
    with session_scope() as db:
        p = StudioProject(
            tenant_id=UUID(tenant),
            name=name,
            duration_ms=2000,
            transcript={"language": "en", "words": [["Hello", 0, 450], ["um", 500, 800], ["world.", 900, 1800]]},
        )
        db.add(p)
        db.flush()
        return str(p.id)


def submit(client, auth, pid, **fields):
    return client.post(POST, headers=auth, json={"prompt": "Remove the filler word.", "project_id": pid, **fields})


def native_run_id(jid):
    with session_scope() as db:
        return db.get_one(Job, UUID(jid)).agent_run_id


def test_replaced_edit_attempt_cannot_change_completed_result(client, make_tenant, model, monkeypatch):
    from video_studio.jobs import STALE_AFTER_S
    from video_studio.studio import agent_job

    tenant, auth = make_tenant()
    pid = project(tenant)
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    script = model(text("The interview is ready."))
    response = submit(client, auth, pid)
    assert response.status_code == 201
    jid = UUID(response.json()["job_id"])
    settings = get_settings()
    real_deliver = agent_job.deliver

    def deliver_then_resume(job, settings):
        if job.attempts == 1:
            with session_scope() as db:
                db.get_one(Job, jid).heartbeat_at = utcnow() - timedelta(seconds=STALE_AFTER_S + 30)
            assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
        return real_deliver(job, settings)

    monkeypatch.setattr(agent_job, "deliver", deliver_then_resume)
    assert execute(jid, settings, None, True) == JobStatus.SUCCEEDED
    assert len(script.requests) == 1
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["agent_response"] == "The interview is ready."
    with session_scope() as db:
        job = db.get_one(Job, jid)
        assert job.status == JobStatus.SUCCEEDED and job.attempts == 2
        assert job.error is None and job.result["agent_response"] == "The interview is ready."


def test_public_edit_cut_undo_native_ledger_replay_and_scoped_reads(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    _, foreign = make_tenant()
    pid = project(tenant)
    calls = []
    monkeypatch.setattr(worker, "enqueue", calls.append)
    script = model(
        tool_use("edit_transcript", {"project_id": pid, "ops": [{"op": "remove_fillers"}]}),
        text("Removed the filler word."),
    )
    headers = {**auth, "Idempotency-Key": "first-edit"}
    response = submit(client, headers, pid, model="claude-haiku", composition_id=pid[:5])
    assert response.status_code == 201, response.text
    receipt = response.json()
    jid, cid = receipt["job_id"], receipt["conversation_id"]
    run_id = native_run_id(jid)
    assert receipt["project_id"] == pid and receipt["resolved_model"] == "claude-haiku-5.5"
    assert submit(client, headers, pid, model="claude-haiku", composition_id=pid).json() == receipt
    assert submit(client, headers, pid, prompt="Different", model="claude-haiku").status_code == 409
    assert client.get(f"{JOBS}/{jid}", headers=foreign).status_code == 404
    assert client.delete(f"{JOBS}/{jid}", headers=foreign).status_code == 404
    assert client.get(f"{JOBS}?type=agent", headers=foreign).json()["data"] == []
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "queued"
    assert calls == [UUID(jid)] and script.requests == []
    assert execute(UUID(jid), get_settings(), None, True) == JobStatus.SUCCEEDED
    assert execute(UUID(jid), get_settings(), None, True) == JobStatus.SUCCEEDED
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()
    assert result["job_state"] == "stopped" and result["result"] == {
        "status": "success",
        "project_changed": True,
        "resolved_model": "claude-haiku-5.5",
        "conversation_id": cid,
        "agent_response": "Removed the filler word.",
    }
    assert client.get(f"{JOBS}?type=agent&project_id={pid}", headers=auth).json()["data"] == [result]
    assert client.get(f"{JOBS}?type=import/project_media", headers=auth).json()["data"] == []
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 409
    assert {t["name"] for t in script.requests[0]["tools"]} == {
        "get_transcript",
        "edit_transcript",
        "list_edits",
        "undo_edit",
    }
    with session_scope() as db:
        edits = db.scalars(select(StudioEdit).where(StudioEdit.agent_run_id == run_id)).all()
        assert len(edits) == 1 and edits[0].diff["changed_ms"] < 0
        ledger = db.scalars(select(AgentLedgerEntry).where(AgentLedgerEntry.run_id == run_id)).all()
        assert len(ledger) == 2 and all(entry.state == "settled" for entry in ledger)
    # Undo on another public turn mutates the existing native edit, without creating another edit row.
    second = model(tool_use("undo_edit", {"project_id": pid}), text("Restored the word."))
    undo_id = submit(client, auth, pid, prompt="Undo the last cut.").json()["job_id"]
    assert execute(UUID(undo_id), get_settings(), None, True) == JobStatus.SUCCEEDED
    restored = client.get(f"{JOBS}/{undo_id}", headers=auth).json()["result"]
    assert restored["project_changed"] and restored["resolved_model"] == "auto" and len(second.requests) == 2
    with session_scope() as db:
        assert db.get_one(StudioProject, UUID(pid)).edl is None
        assert db.scalar(
            select(StudioEdit.undone_by_agent_run_id).where(StudioEdit.agent_run_id == run_id)
        ) == native_run_id(undo_id)


def test_cancel_queued_and_broker_recovery_without_duplicate_submission(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    script = model(text("OK"))
    pid = project(tenant)

    def offline(_):
        raise OSError("broker unavailable")

    monkeypatch.setattr(worker, "enqueue", offline)
    receipt = submit(client, {**auth, "Idempotency-Key": "queued"}, pid).json()
    jid = UUID(receipt["job_id"])
    assert jid in requeue_lost(-1)
    # Queued native turns neither time out as running nor admit competing native messages.
    with session_scope() as db:
        run = db.get_one(AgentRun, db.get_one(Job, jid).agent_run_id)
        run.started_at = utcnow() - timedelta(hours=2)
    runner.reap_if_dead(get_settings(), UUID(tenant), UUID(receipt["conversation_id"]))
    assert (
        client.post(
            f"/v1/agent/conversations/{receipt['conversation_id']}/messages",
            headers=auth,
            json={"text": "Competing native turn."},
        ).status_code
        == 409
    )
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "cancelled"
    assert execute(jid, get_settings(), None, True) == JobStatus.CANCELLED
    assert script.requests == []


def test_cancel_during_model_call_stops_before_any_tool(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    pid = project(tenant)
    model(tool_use("edit_transcript", {"project_id": pid, "ops": [{"op": "remove_fillers"}]}))
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    receipt = submit(client, auth, pid).json()
    jid = UUID(receipt["job_id"])
    entered, release = threading.Event(), threading.Event()
    call = runner._call

    def paused(*args, **kw):
        entered.set()
        assert release.wait(20)
        return call(*args, **kw)

    monkeypatch.setattr(runner, "_call", paused)
    with ThreadPoolExecutor(1) as executor:
        work = executor.submit(execute, jid, get_settings(), None, True)
        try:
            assert entered.wait(15)
            assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
            assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "running"
        finally:
            release.set()
        assert work.result(30) == JobStatus.CANCELLED
    with session_scope() as db:
        assert db.scalar(select(StudioEdit.id).where(StudioEdit.project_id == UUID(pid))) is None
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "cancelled"


@pytest.mark.parametrize("state", ["finished", "abandoned", "model_changed"])
def test_worker_reconciles_native_state_without_replaying_tools(client, make_tenant, model, monkeypatch, state):
    tenant, auth = make_tenant()
    pid = project(tenant)
    script = model(text("Already finished."))
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    receipt = submit(client, auth, pid).json()
    jid, cid = UUID(receipt["job_id"]), UUID(receipt["conversation_id"])
    run_id = native_run_id(str(jid))
    if state == "model_changed":
        monkeypatch.setattr(get_settings(), "agent_enabled", False)
    else:
        with session_scope() as db:
            assert runner.activate_reserved(db, UUID(tenant), cid, run_id, None)
        if state == "finished":
            runner.run_turn(get_settings(), UUID(tenant), cid, run_id, can_ask=False)
        else:
            with session_scope() as db:
                db.get_one(AgentRun, run_id).resumed_at = utcnow() - timedelta(hours=2)
    status = execute(jid, get_settings(), None, True)
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    if state == "finished":
        assert status == JobStatus.SUCCEEDED and result["project_changed"] is False and len(script.requests) == 1
    else:
        assert status == JobStatus.FAILED and script.requests == []
        assert result["error_code"] == ("abandoned" if state == "abandoned" else "model_unavailable")


@pytest.mark.parametrize(
    "fields",
    [
        {"project_name": "new"},
        {"team_access": "edit"},
        {"callback_url": "https://example.org/#fragment"},
        {"conversation_id": "malformed"},
        {"model": "unknown"},
        {"prompt": "   "},
        {"composition_id": "malformed"},
        {"unknown": True},
        {"model": None},
    ],
)
def test_invalid_edit_requests_return_before_dispatch(client, make_tenant, model, monkeypatch, fields):
    tenant, headers = make_tenant()
    script = model(text("unused"))
    monkeypatch.setattr(worker, "enqueue", lambda _: pytest.fail("invalid request enqueued"))
    assert submit(client, headers, project(tenant), **fields).status_code == 400
    assert not script.requests


def test_foreign_project_and_unavailable_requests(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    other, _ = make_tenant()
    pid = project(tenant)
    foreign = project(other)
    script = model(text("unused"))
    monkeypatch.setattr(worker, "enqueue", lambda _: pytest.fail("rejected request enqueued"))
    assert submit(client, auth, foreign).status_code == 404
    assert submit(client, auth, pid, composition_id=foreign).status_code == 404
    monkeypatch.setattr(get_settings(), "agent_monthly_budget_usd", 0)
    assert submit(client, auth, pid).status_code == 402
    monkeypatch.setattr(get_settings(), "agent_enabled", False)
    assert submit(client, auth, pid).status_code == 403
    with session_scope() as db:
        for table in (Job, AgentRun, AgentConversation, AgentAction):
            assert db.scalar(select(func.count()).select_from(table).where(table.tenant_id == UUID(tenant))) == 0
    assert not script.requests


def test_mixed_job_pages_keep_keyset_across_tied_times(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    model(text("unused"))
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    pid = project(tenant)
    ids = [submit(client, auth, pid).json()["job_id"] for _ in range(2)]
    media = client.post(
        JOBS + "/import/project_media",
        headers=auth,
        json={"add_media": {"record.wav": {"url": "https://media.example.com/record.wav"}}},
    )
    assert media.status_code == 201, media.text
    ids.append(media.json()["job_id"])
    when = utcnow() - timedelta(minutes=2)
    with session_scope() as db:
        for jid in ids:
            db.get_one(Job, UUID(jid)).created_at = when
    pages = []
    params = {"limit": 1}
    for _ in ids:
        response = client.get(JOBS, headers=auth, params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        pages.append(page["data"][0]["job_id"])
        cursor = page["pagination"].get("next_cursor")
        if cursor:
            assert client.get(JOBS, headers=auth, params={"cursor": cursor, "type": "agent"}).status_code == 400
            params["cursor"] = cursor
    assert pages == sorted(ids, reverse=True) and cursor is None


def test_concurrent_receipts_share_one_native_run_and_provider_delivery(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    model(text("unused"))
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)
    pid = project(tenant)
    headers = {**auth, "Idempotency-Key": "concurrent-edit"}
    with ThreadPoolExecutor(4) as pool:
        responses = list(pool.map(lambda _: submit(client, headers, pid), range(4)))
    assert all(r.status_code == 201 and r.json() == responses[0].json() for r in responses)
    assert sent == [UUID(responses[0].json()["job_id"])]
    with session_scope() as db:
        for typ in (AgentConversation, AgentRun, Job):
            assert db.scalar(select(func.count()).select_from(typ).where(typ.tenant_id == UUID(tenant))) == 1


def test_forbidden_paid_tools_never_start_media_jobs(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    pid = project(tenant)
    script = model(tool_use("render_project", {"project_id": pid}), text("Rendering is unavailable."))
    sent = []
    monkeypatch.setattr(worker, "enqueue", sent.append)
    jid = UUID(submit(client, auth, pid, prompt="Generate and render a movie.").json()["job_id"])
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED
    result = client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]
    assert result["project_changed"] is False and "ai_credits_used" not in result and "media_seconds_used" not in result
    assert sent == [jid] and len(script.requests) == 2
    with session_scope() as db:
        assert db.scalar(select(Job.id).where(Job.tenant_id == UUID(tenant), Job.id != jid)) is None


def test_recovered_delivery_cancels_only_after_live_run_confirms(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    model(text("unused"))
    pid = project(tenant)
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    receipt = submit(client, auth, pid).json()
    jid, cid = UUID(receipt["job_id"]), UUID(receipt["conversation_id"])
    run_id = native_run_id(str(jid))
    with session_scope() as db:
        assert runner.activate_reserved(db, UUID(tenant), cid, run_id, None)
    assert client.delete(f"{JOBS}/{jid}", headers=auth).status_code == 204
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["job_state"] == "running"
    with session_scope() as db:
        # Simulate the original Celery worker dying before it can record its acknowledgement.
        db.get_one(Job, jid).status = JobStatus.FAILED
        db.get_one(AgentRun, run_id).resumed_at = utcnow() - timedelta(hours=1)
        # recover_deliveries takes the oldest 100 stranded runs of every tenant, and the shard database is shared:
        # close earlier tests' open runs so this one cannot fall outside the batch.
        from video_studio.db import TERMINAL
        from video_studio.studio import agent_job

        # The same condition as recover_deliveries: a terminal edit job of the run's own tenant, and a run that is
        # queued or running past the cutoff.
        cutoff = utcnow() - timedelta(seconds=2 * get_settings().agent_max_run_seconds)
        eligible = (
            select(AgentRun.id)
            .join(Job, Job.agent_run_id == AgentRun.id)
            .where(
                Job.kind == agent_job.KIND,
                Job.status.in_(TERMINAL),
                AgentRun.tenant_id == Job.tenant_id,
                AgentRun.id != run_id,
                or_(
                    AgentRun.status == "queued",
                    and_(
                        AgentRun.status == "running",
                        func.coalesce(AgentRun.resumed_at, AgentRun.started_at) < cutoff,
                    ),
                ),
            )
        )
        db.execute(update(AgentRun).where(AgentRun.id.in_(eligible)).values(status="failed"))
    from video_studio.studio.agent_job import recover_deliveries

    recover_deliveries(get_settings())
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["error_code"] == "abandoned"


def test_ready_run_remains_observable_before_delivery_ack(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    pid = project(tenant)
    script = model(
        tool_use("edit_transcript", {"project_id": pid, "ops": [{"op": "remove_fillers"}]}), text("Updated.")
    )
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    receipt = submit(client, auth, pid).json()
    jid, cid = UUID(receipt["job_id"]), UUID(receipt["conversation_id"])
    run_id = native_run_id(str(jid))
    with session_scope() as db:
        assert runner.activate_reserved(db, UUID(tenant), cid, run_id, None)
    runner.run_turn(get_settings(), UUID(tenant), cid, run_id, can_ask=False)
    assert client.get(f"{JOBS}/{jid}", headers=auth).json()["result"]["project_changed"]
    assert execute(jid, get_settings(), None, True) == JobStatus.SUCCEEDED and len(script.requests) == 2


@pytest.mark.parametrize("empty_key", ["", "   "])
def test_empty_retry_key_rejected_before_queuing(client, make_tenant, empty_key):
    tenant, headers = make_tenant("empty retry key")
    target = project(tenant)
    request = {"project_id": str(target), "prompt": "Remove the opening word."}
    for _ in range(2):
        response = client.post(POST, headers={**headers, "Idempotency-Key": empty_key}, json=request)
        assert response.status_code == 400
    with session_scope() as db:
        assert db.scalar(select(func.count(Job.id)).where(Job.tenant_id == UUID(tenant))) == 0


@pytest.mark.parametrize("first", ["video_studio.studio.agent_job", "video_studio.agent.outcomes"])
def test_worker_imports_edit_delivery_and_schedules_from_a_fresh_process(first):
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib,sys; importlib.import_module(sys.argv[1]); "
            "from video_studio.studio.agent_job import recover_deliveries, run_agent_job; "
            "from video_studio.agent import schedules; from video_studio.api import app",
            first,
        ],
        check=True,
        timeout=300,
    )


def test_follow_up_turn_sees_history_and_undoes_the_prior_edit(client, make_tenant, model, monkeypatch):
    import json

    tenant, auth = make_tenant()
    pid = project(tenant)
    script = model(
        tool_use("edit_transcript", {"project_id": pid, "ops": [{"op": "remove_fillers"}]}),
        text("Removed the filler."),
        tool_use("undo_edit", {"project_id": pid}),
        text("Restored the word."),
    )
    deliveries = []
    monkeypatch.setattr(worker, "enqueue", deliveries.append)
    first = submit(client, auth, pid, prompt="Cut um.").json()
    cid = first["conversation_id"]
    key = {**auth, "Idempotency-Key": "second-turn"}
    args = {"conversation_id": cid, "prompt": "Undo that cut."}
    assert submit(client, key, pid, **args).status_code == 409
    assert execute(UUID(first["job_id"]), get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
    second = submit(client, key, pid, **args)
    assert second.status_code == 201, second.text
    second = second.json()
    assert (
        second["conversation_id"] == cid
        and second["job_id"] != first["job_id"]
        and second["resolved_model"] == "inherited"
    )
    assert submit(client, key, pid, **args).json() == second
    assert submit(client, key, pid, model="auto", **args).status_code == 409
    assert execute(UUID(second["job_id"]), get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
    result = client.get(JOBS + "/" + second["job_id"], headers=auth).json()["result"]
    assert result["project_changed"] and result["resolved_model"] == "inherited" and result["conversation_id"] == cid
    context = json.dumps(script.requests[2]["messages"])
    assert all(turn in context for turn in ["Cut um.", "Removed the filler.", "Undo that cut."])
    assert len(deliveries) == 2
    with session_scope() as db:
        assert db.scalar(select(func.count(AgentRun.id)).where(AgentRun.conversation_id == UUID(cid))) == 2
        assert db.scalar(select(StudioEdit.undone_at).where(StudioEdit.project_id == UUID(pid))) is not None


def test_resume_honors_the_original_workspace_project_and_model(client, make_tenant, model, monkeypatch):
    tenant, auth = make_tenant()
    other, other_auth = make_tenant()
    pid, sibling, foreign = project(tenant), project(tenant), project(other)
    model(text("First turn complete."))
    monkeypatch.setattr(worker, "enqueue", lambda _: None)
    first = submit(client, auth, pid).json()
    cid = first["conversation_id"]
    assert execute(UUID(first["job_id"]), get_settings(), None, final_attempt=True) == JobStatus.SUCCEEDED
    assert submit(client, auth, pid, conversation_id=str(uuid4())).status_code == 404
    assert submit(client, other_auth, foreign, conversation_id=cid).status_code == 404
    assert submit(client, auth, sibling, conversation_id=cid).status_code == 400
    with session_scope() as db:
        previous = db.get_one(AgentRun, native_run_id(first["job_id"]))
        previous.model = "previously-installed-model"
    assert submit(client, auth, pid, conversation_id=cid).status_code == 403
    selected = submit(client, auth, pid, conversation_id=cid, model="claude-haiku")
    assert selected.status_code == 201 and selected.json()["resolved_model"] == "claude-haiku-5.5"
