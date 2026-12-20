# ruff: noqa: F811
"""Project editing scope is stored in PostgreSQL and enforced on the actual model/tool/approval paths."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError

from tests.test_agent import _message, agent_on, model, text, tool_use  # noqa: F401
from tests.test_agent_permissions import _actions, _answer, _modes, _say
from video_studio import agent_api
from video_studio.agent import runner, tools
from video_studio.config import get_settings
from video_studio.db import (
    AgentConversation,
    AgentLedgerEntry,
    AgentNote,
    AgentRun,
    Job,
    StudioProject,
    session_scope,
    utcnow,
)

NAMES = {"get_transcript", "edit_transcript", "list_edits", "undo_edit"}


def project(tenant, word="included"):
    with session_scope() as db:
        row = StudioProject(
            tenant_id=UUID(tenant),
            name=word,
            duration_ms=2000,
            transcript={"words": [["um", 0, 500], [word, 900, 1600]]},
        )
        db.add(row)
        db.flush()
        return str(row.id)


def create(client, headers, project_id):
    return client.post(
        "/v1/agent/conversations", json={"project_id": project_id, "title": "Scoped editing"}, headers=headers
    )


def use(call_id, name, args):
    return {"type": "tool_use", "id": call_id, "name": name, "input": args}


def test_same_tenant_other_projects_memory_and_paid_actions_cannot_escape_scope(client, make_tenant, model):
    owner, headers = make_tenant()
    outsider, foreign = make_tenant()
    target, other = project(owner), project(owner, "OTHER_SECRET")
    with session_scope() as db:
        db.add(AgentNote(tenant_id=UUID(owner), source="user", text="MEMORY_SECRET"))
    assert create(client, headers, project(outsider, "foreign")).status_code == 404
    got = create(client, headers, target)
    assert got.status_code == 201 and got.json()["project_id"] == target
    conv = got.json()["id"]
    url = f"/v1/agent/conversations/{conv}"
    assert client.get(url, headers=headers).json()["project_id"] == target
    select_tools = "/v1/agent/tools"
    assert {
        t["name"] for t in client.get(select_tools, headers=headers, params={"conversation_id": conv}).json()
    } == NAMES
    assert client.get(select_tools, headers=foreign, params={"conversation_id": conv}).status_code == 404
    assert client.put(url + "/grants", headers=headers, json={"tools": ["delete_project"]}).status_code == 422
    assert client.put(url + "/tool-modes", headers=headers, json={"modes": {"create_job": "ask"}}).status_code == 422
    _modes(client, headers, conv, edit_transcript="ask")
    edit = {"project_id": target, "ops": [{"op": "remove_fillers"}]}
    wrong_edit = edit | {"project_id": other}
    scripted = model(
        _message(
            [
                use("bad1", "get_transcript", {"project_id": other}),
                use("bad2", "edit_transcript", wrong_edit),
                use("bad3", "create_job", {"topic": "should never run"}),
                use("bad4", "get_account", {}),
                use("good1", "get_transcript", {"project_id": target}),
            ],
            "tool_use",
        ),
        tool_use("edit_transcript", edit, id_="edit"),
        tool_use("list_edits", {"project_id": target}, id_="edits"),
        tool_use("undo_edit", {"project_id": target}, id_="undo"),
        text("Finished"),
    )
    pending = _say(client, headers, conv).json()["run"]
    assert pending["status"] == "waiting"
    assert [a["name"] for a in pending["asks"]] == ["edit_transcript"]
    assert pending["asks"][0]["input"]["project_id"] == target
    finished = _answer(client, headers, conv, pending["id"]).json()["run"]
    assert finished["status"] == "succeeded" and finished["model_calls"] == 5
    for request in scripted.requests:
        assert {t["name"] for t in request["tools"]} == NAMES
        assert all(t["input_schema"]["properties"]["project_id"]["enum"] == [target] for t in request["tools"])
        assert target in request["system"][0]["text"]
        assert len(request["system"]) == 1
        assert all(token not in json.dumps(request) for token in ["MEMORY_SECRET", "OTHER_SECRET"])
    assert "[1]included" in json.dumps(scripted.requests[1])
    assert ("edit_transcript", "ok") in _actions(conv) and ("undo_edit", "ok") in _actions(conv)
    assert ("edit_transcript", "denied") in _actions(conv)
    assert client.get(f"/v1/studio/projects/{other}/edits", headers=headers).json() == []
    with session_scope() as db:
        assert db.scalar(select(func.count(Job.id)).where(Job.tenant_id == UUID(owner))) == 0
    # A caller cannot use native approve=True to widen the durable run scope.
    for name, raw in [("edit_transcript", wrong_edit), ("render_project", {"project_id": target}), ("get_account", {})]:
        _, failed = tools.execute(get_settings(), name, raw, UUID(owner), UUID(pending["id"]), "manual", approved=True)
        assert failed


@pytest.mark.parametrize("hard", [False, True])
def test_removed_project_preserves_history_and_cost_but_new_and_waiting_turns_fail_closed(
    client, make_tenant, model, hard
):
    owner, headers = make_tenant()
    target = project(owner)
    conv = create(client, headers, target).json()["id"]
    _modes(client, headers, conv, edit_transcript="check_first")
    mock = model(tool_use("edit_transcript", {"project_id": target, "ops": [{"op": "remove_fillers"}]}))
    pending = _say(client, headers, conv).json()["run"]
    assert pending["status"] == "waiting"
    with session_scope() as db:
        if hard:
            db.execute(delete(StudioProject).where(StudioProject.id == UUID(target)))
        else:
            db.get(StudioProject, UUID(target)).deleted_at = utcnow()
    finished = _answer(client, headers, conv, pending["id"]).json()["run"]
    assert (finished["status"], finished["stop_reason"]) == ("failed", "project_unavailable")
    assert len(mock.requests) == 1 and finished["model_calls"] == 1
    detail = client.get(f"/v1/agent/conversations/{conv}", headers=headers).json()
    assert detail["project_id"] == target and detail["approved_tools"] == [] and detail["messages"]
    assert _say(client, headers, conv).status_code == 404
    assert client.get("/v1/agent/tools", params={"conversation_id": conv}, headers=headers).json() == []
    assert create(client, headers, target).status_code == 404
    with session_scope() as db:
        assert (
            db.scalar(select(AgentLedgerEntry.actual_micros).where(AgentLedgerEntry.run_id == UUID(pending["id"]))) > 0
        )


def test_binding_is_immutable_and_reservation_rolls_back_with_caller(client, make_tenant, agent_on):
    owner, headers = make_tenant()
    pid = UUID(project(owner))
    conv = UUID(create(client, headers, str(pid)).json()["id"])
    for replacement in [None, uuid4()]:
        with pytest.raises(DBAPIError), session_scope() as db:
            db.execute(update(AgentConversation).where(AgentConversation.id == conv).values(project_id=replacement))
    with pytest.raises(RuntimeError, match="simulate rollback"), session_scope() as db:
        row = agent_api.new_conversation(db, UUID(owner), project_id=pid)
        cid = row.id
        rid = runner.reserve_turn(db, get_settings(), UUID(owner), cid, "Edit this")
        raise RuntimeError("simulate rollback")
    with session_scope() as db:
        assert db.get(AgentRun, rid) is None and db.get(AgentConversation, cid) is None
        assert db.get(AgentConversation, conv).project_id == pid


def test_mismatched_worker_ids_never_finish_or_charge_another_native_run(client, make_tenant, agent_on):
    owner, headers = make_tenant()
    outsider, _ = make_tenant()
    target = project(owner)
    first = UUID(create(client, headers, target).json()["id"])
    second = UUID(create(client, headers, target).json()["id"])
    rid = runner.start_run(get_settings(), UUID(owner), first, "Edit this")
    for tenant, conversation in [(UUID(outsider), first), (UUID(owner), second)]:
        with pytest.raises(runner.ConversationGone):
            runner.run_turn(get_settings(), tenant, conversation, rid, client=object())
    with session_scope() as db:
        assert db.get(AgentRun, rid).status == "running"
        assert db.scalar(select(func.count(AgentLedgerEntry.id)).where(AgentLedgerEntry.run_id == rid)) == 0


def test_migration_preserves_general_chats_and_refuses_to_remove_an_active_scope(database, monkeypatch):
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import MetaData, Table, create_engine, inspect
    from sqlalchemy.schema import CreateSchema, DropSchema

    from video_studio import db as models

    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    schema = f"agent_scope_{uuid4().hex}"
    admin = models.get_engine()
    with admin.begin() as conn:
        conn.execute(CreateSchema(schema))
    engine = create_engine(admin.url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(models, "get_engine", lambda: engine)
    previous = "studio_edit_undo_run_01"
    revision = "studio_agent_project_scope_01"
    try:
        command.upgrade(cfg, previous)
        historical = MetaData()
        tenants, chats = (Table(name, historical, autoload_with=engine) for name in ("tenants", "agent_conversations"))
        owner, general, scoped = uuid4(), uuid4(), uuid4()
        now = utcnow()
        with engine.begin() as conn:
            conn.execute(tenants.insert().values(id=owner, name="legacy", created_at=now))
            conn.execute(chats.insert().values(id=general, tenant_id=owner, created_at=now, updated_at=now))
        command.upgrade(cfg, revision)
        bound = Table("agent_conversations", MetaData(), autoload_with=engine)
        with engine.begin() as conn:
            assert conn.execute(select(bound.c.project_id).where(bound.c.id == general)).one() == (None,)
            conn.execute(
                bound.insert().values(id=scoped, tenant_id=owner, project_id=uuid4(), created_at=now, updated_at=now)
            )
        with pytest.raises(RuntimeError, match="access boundary"):
            command.downgrade(cfg, previous)
        with engine.begin() as conn:
            conn.execute(delete(bound).where(bound.c.id == scoped))
        command.downgrade(cfg, previous)
        assert "project_id" not in {c["name"] for c in inspect(engine).get_columns("agent_conversations")}
        command.upgrade(cfg, "head")
        command.check(cfg)
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
