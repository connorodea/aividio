"""Comprehensive tests for headless `video-studio ask` and the full `video-studio agent ...` CLI suite.

Covers every route in agent_api.py, agent_cost_api.py, agent_memory_api.py, and agent_schedule_api.py:
- HTTP client methods (via httpx.MockTransport)
- CLI commands in human-readable and `--json` modes (single JSON document on stdout, nothing else)
- Non-TTY / `--once` / `--yes` headless behavior (no prompts)
- Non-zero exit codes on API and validation errors
- Route-to-command coverage check against all four agent FastAPI routers
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tests.test_cli_agent import CONV, JOB, OFF, ON, RUN, TIMELINE, TRACE_WITH_VIDEO, FakeAgent, _event
from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli, cli_agent, cli_agent_admin
from video_studio.client import Client, ClientConfig, ClientError

RUN_ID = "22222222-0000-0000-0000-000000000002"
OUTCOME_ID = "44444444-0000-0000-0000-000000000001"
NOTE_ID = "55555555-0000-0000-0000-000000000001"
SCHED_ID = "66666666-0000-0000-0000-000000000001"
ALERT_ID = "77777777-0000-0000-0000-000000000001"
PROJ_ID = "88888888-0000-0000-0000-000000000001"

CONVERSATION = {
    "id": CONV,
    "project_id": None,
    "title": "Ocean tides",
    "granted_tools": ["cancel_job"],
    "tool_modes": {"create_job": "ask"},
    "approved_tools": ["create_job"],
    "created_at": "2026-12-01T10:00:00Z",
    "updated_at": "2026-12-01T10:05:00Z",
}

CONVERSATION_DETAIL = {
    **CONVERSATION,
    "messages": [
        {
            "seq": 1,
            "role": "user",
            "content": [{"type": "text", "text": "Make a video about tides"}],
            "created_at": "2026-12-01T10:00:01Z",
        },
        {
            "seq": 2,
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Working on it."},
                {"type": "tool_use", "name": "create_job", "input": {"topic": "tides"}},
            ],
            "created_at": "2026-12-01T10:00:05Z",
        },
    ],
}

RUN_OBJ = {
    "id": RUN_ID,
    "conversation_id": CONV,
    "status": "succeeded",
    "stop_reason": "end_turn",
    "error": None,
    "model": "anthropic/claude-haiku-5.5",
    "asks": None,
    "interrupted_at": None,
    "steers_waiting": 0,
    "tool_calls": 1,
    "model_calls": 2,
    "input_tokens": 500,
    "output_tokens": 120,
    "cache_write_tokens": 0,
    "cache_read_tokens": 300,
    "claude_usd": 0.0012,
    "claude_unsettled_usd": 0.0,
    "started_at": "2026-12-01T10:00:01Z",
    "finished_at": "2026-12-01T10:00:08Z",
}

ACTION_OBJ = {
    "id": "99999999-0000-0000-0000-000000000001",
    "run_id": RUN_ID,
    "tool": "create_job",
    "outcome": "ok",
    "status_code": 202,
    "arguments": {"topic": "tides"},
    "batch_id": None,
    "created_at": "2026-12-01T10:00:03Z",
    "finished_at": "2026-12-01T10:00:04Z",
}

OUTCOME_OBJ = {
    "id": OUTCOME_ID,
    "conversation_id": CONV,
    "job_id": JOB,
    "brief": {"shape": "vertical"},
    "status": "watching",
    "reason": None,
    "revisions": 0,
    "max_revisions": 2,
    "passes": [],
    "created_at": "2026-12-01T10:00:04Z",
    "finished_at": None,
}

TOOL_OBJ = {
    "name": "cancel_job",
    "description": "Stop a queued or running job",
    "paid": False,
    "needs_grant": True,
    "always_ask": False,
}

NOTE_OBJ = {
    "id": NOTE_ID,
    "text": "Keep videos under 30 seconds",
    "source": "user",
    "run_id": None,
    "created_at": "2026-12-01T09:00:00Z",
}

SCHEDULE_OBJ = {
    "id": SCHED_ID,
    "name": "Morning tides",
    "prompt": "Make a video about tides",
    "cron": "0 9 * * 1-5",
    "time_zone": "America/Denver",
    "missed_policy": "skip",
    "mode": "cron",
    "delay_seconds": None,
    "max_runs": None,
    "runs_done": 1,
    "status": "active",
    "pause_reason": None,
    "granted_tools": ["cancel_job"],
    "max_usd_per_run": 0.1,
    "max_paid_actions": 1,
    "next_run_at": "2026-12-02T16:00:00Z",
    "consecutive_failures": 0,
    "created_at": "2026-12-01T08:00:00Z",
    "updated_at": "2026-12-01T08:00:00Z",
}

OCCURRENCE_OBJ = {
    "id": "aaaaaaaa-0000-0000-0000-000000000001",
    "scheduled_for": "2026-12-01T16:00:00Z",
    "status": "succeeded",
    "detail": "end_turn",
    "conversation_id": CONV,
    "run_id": RUN_ID,
    "started_at": "2026-12-01T16:00:01Z",
    "finished_at": "2026-12-01T16:00:12Z",
}

ALERT_OBJ = {
    "id": ALERT_ID,
    "schedule_id": SCHED_ID,
    "schedule_name": "Morning tides",
    "reason": "budget reached",
    "created_at": "2026-12-01T16:05:00Z",
    "read_at": None,
}

COSTS_OBJ = {
    "month": "2026-12",
    "model": "anthropic/claude-haiku-5.5",
    "price_version": "2026-10-31",
    "tenant_cap_usd": 10.0,
    "claude": {
        "reconciled_usd": 0.0125,
        "estimated_usd": 0.0,
        "charged_usd": 0.0125,
        "reserved_for_reconciled_usd": 0.02,
        "model_calls": 3,
        "reconciled_calls": 3,
        "estimated_calls": 0,
        "uncertain_calls": 0,
        "refused_calls": 0,
        "input_tokens": 1200,
        "output_tokens": 350,
        "cache_write_tokens": 0,
        "cache_read_tokens": 800,
    },
    "provider": {
        "recorded_usd": 0.05,
        "jobs": 2,
        "jobs_with_a_record": 2,
        "agent_recorded_usd": 0.05,
        "agent_jobs": 2,
        "not_recorded": ["script calls on unresearched jobs"],
    },
}


# ---------- headless `ask --once` / `--json` / non-TTY ----------


def test_ask_once_never_prompts_and_returns_zero(use_client, console, monkeypatch):  # noqa: F811
    c = use_client(FakeAgent(trace=TRACE_WITH_VIDEO))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt in --once mode"))
    assert cli.main(["ask", "--once", "make a video about tides"]) == 0
    assert c.sent == [(CONV, "make a video about tides")]
    out = _out(console)
    assert "I started your video about ocean tides." in out
    assert JOB in out


def test_ask_non_tty_implies_once_without_prompting(use_client, console, monkeypatch):  # noqa: F811
    c = use_client(FakeAgent())
    monkeypatch.setattr(cli_agent, "_is_tty", lambda: False)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("non-TTY must not prompt"))
    assert cli.main(["ask", "make a video about tides"]) == 0
    assert c.sent == [(CONV, "make a video about tides")]


def test_ask_json_emits_single_json_document_on_stdout(use_client, console, capsys, monkeypatch):  # noqa: F811
    c = use_client(FakeAgent(trace=TRACE_WITH_VIDEO))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt in --json mode"))
    assert cli.main(["ask", "--json", "make a video about tides"]) == 0
    captured = capsys.readouterr()
    assert _out(console) == ""
    data = json.loads(captured.out)
    assert data["conversation_id"] == CONV
    assert data["run_id"] == RUN
    assert data["status"] == "succeeded"
    assert data["stop_reason"] == "end_turn"
    assert data["reply"] == "I started your video about ocean tides."
    assert data["videos"] == [{"job_id": JOB, "status": "succeeded", "download_url": f"http://api/v1/media/{JOB}.mp4"}]
    assert len(data["events"]) == len(TIMELINE)
    assert c.sent == [(CONV, "make a video about tides")]


def test_ask_once_continue_existing_conversation(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeAgent())
    assert cli.main(["ask", "--once", "--json", "--conversation", CONV, "add captions"]) == 0
    assert c.started_titles == []
    assert c.sent == [(CONV, "add captions")]
    assert json.loads(capsys.readouterr().out)["conversation_id"] == CONV


def test_ask_once_with_project_id_binds_conversation(use_client, console, capsys):  # noqa: F811
    created = []
    agent = FakeAgent()

    def create_conv(title=None, project_id=None):
        created.append((title, project_id))
        return {"id": CONV, "title": title, "project_id": project_id}

    agent.agent_create_conversation = create_conv
    use_client(agent)
    assert cli.main(["ask", "--once", "--json", "--project-id", PROJ_ID, "tighten intro"]) == 0
    assert created == [("tighten intro", PROJ_ID)]
    assert json.loads(capsys.readouterr().out)["conversation_id"] == CONV


def test_ask_once_waiting_without_approval_exits_nonzero_without_prompting(use_client, console, capsys, monkeypatch):  # noqa: F811
    timeline = [
        _event(1, RUN, "run_started", text="x"),
        _event(2, RUN, "waiting", asks=[{"id": "t1", "name": "delete_draft", "input": {"draft_id": "d1"}}]),
    ]
    c = use_client(FakeAgent(timeline=timeline))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt in --once mode"))
    assert cli.main(["ask", "--once", "--json", "delete it"]) == 1
    assert c.answers == []
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "waiting"
    assert data["asks"][0]["name"] == "delete_draft"


def test_ask_once_yes_auto_approves_waiting_tool(use_client, console, capsys, monkeypatch):  # noqa: F811
    timeline = [
        _event(1, RUN, "run_started", text="x"),
        _event(2, RUN, "waiting", asks=[{"id": "t1", "name": "delete_draft", "input": {}}]),
        _event(3, RUN, "run_finished", status="succeeded", stop_reason="end_turn", reply="Deleted."),
    ]
    c = use_client(FakeAgent(timeline=timeline))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt with --yes"))
    assert cli.main(["ask", "--once", "--yes", "--json", "delete it"]) == 0
    assert c.answers == [(CONV, RUN, True)]
    assert json.loads(capsys.readouterr().out)["reply"] == "Deleted."


def test_ask_once_deny_auto_denies_waiting_tool(use_client, console, capsys, monkeypatch):  # noqa: F811
    timeline = [
        _event(1, RUN, "run_started", text="x"),
        _event(2, RUN, "waiting", asks=[{"id": "t1", "name": "delete_draft", "input": {}}]),
        _event(3, RUN, "run_finished", status="succeeded", stop_reason="end_turn", reply="Kept."),
    ]
    c = use_client(FakeAgent(timeline=timeline))
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt with --deny"))
    assert cli.main(["ask", "--once", "--deny", "--json", "delete it"]) == 0
    assert c.answers == [(CONV, RUN, False)]
    assert json.loads(capsys.readouterr().out)["reply"] == "Kept."


def test_ask_json_agent_off_writes_stderr_not_stdout(use_client, console, capsys):  # noqa: F811
    use_client(FakeAgent(status=OFF))
    assert cli.main(["ask", "--json", "hi"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "agent is off" in captured.err.lower()


def test_ask_once_rejects_conversation_and_project_id_together(use_client, console, capsys):  # noqa: F811
    use_client(FakeAgent())
    assert cli.main(["ask", "--once", "--conversation", CONV, "--project-id", PROJ_ID, "hi"]) == 1
    assert "--conversation and --project-id" in capsys.readouterr().err


def test_ask_non_tty_reads_piped_stdin_when_no_text_args(use_client, console, capsys, monkeypatch):  # noqa: F811
    c = use_client(FakeAgent())
    monkeypatch.setattr(cli_agent, "_is_tty", lambda: False)
    monkeypatch.setattr(cli_agent, "_read_piped_stdin", lambda: "piped prompt")
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt"))
    assert cli.main(["ask", "--json"]) == 0
    assert c.sent == [(CONV, "piped prompt")]
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"


def test_agent_memory_and_schedule_delete_prompt_on_tty_without_yes(use_client, console, monkeypatch):  # noqa: F811
    c = use_client(FakeClient(agent_memory_delete=NOTE_OBJ, agent_schedule_cancel=SCHEDULE_OBJ))
    monkeypatch.setattr(cli_agent_admin, "_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    assert cli.main(["agent", "memory", "delete", NOTE_ID]) == 1
    assert cli.main(["agent", "schedules", "delete", SCHED_ID]) == 1
    assert c.calls == []


def test_agent_schedules_create_continuous_mode(use_client, console, capsys):  # noqa: F811
    cont = {**SCHEDULE_OBJ, "mode": "continuous", "cron": "", "delay_seconds": 3600, "max_runs": 5}
    c = use_client(FakeClient(agent_schedule_create=cont))
    assert (
        cli.main(
            [
                "agent",
                "schedules",
                "create",
                "--name",
                "Series",
                "--prompt",
                "Next episode",
                "--mode",
                "continuous",
                "--delay-seconds",
                "3600",
                "--max-runs",
                "5",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == cont
    assert c.calls == [
        (
            "agent_schedule_create",
            ({"name": "Series", "prompt": "Next episode", "mode": "continuous", "delay_seconds": 3600, "max_runs": 5},),
            {},
        )
    ]


# ---------- `video-studio agent ...` commands ----------


def test_agent_status_human_and_json(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(agent_status=ON))
    assert cli.main(["agent", "status"]) == 0
    assert "anthropic/claude-haiku-5.5" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == ON
    assert len(c.calls) == 2


def test_agent_tools_human_and_json(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(agent_tools=[TOOL_OBJ]))
    assert cli.main(["agent", "tools", "--conversation", CONV]) == 0
    assert "cancel_job" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "tools", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [TOOL_OBJ]
    assert c.calls == [
        ("agent_tools", (), {"conversation_id": CONV}),
        ("agent_tools", (), {"conversation_id": None}),
    ]


def test_agent_conversations_list_create_show(use_client, console, capsys):  # noqa: F811
    c = use_client(
        FakeClient(
            agent_conversations=[CONVERSATION],
            agent_create_conversation=CONVERSATION,
            agent_conversation=CONVERSATION_DETAIL,
        )
    )
    assert cli.main(["agent", "conversations", "list", "--limit", "10"]) == 0
    assert "Ocean tides" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "conversations", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [CONVERSATION]

    assert (
        cli.main(["agent", "conversations", "create", "--title", "Ocean tides", "--project-id", PROJ_ID, "--json"]) == 0
    )
    assert json.loads(capsys.readouterr().out) == CONVERSATION

    assert cli.main(["agent", "conversations", "show", CONV]) == 0
    assert "Make a video about tides" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "conversations", "show", CONV, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == CONVERSATION_DETAIL
    assert ("agent_create_conversation", (), {"title": "Ocean tides", "project_id": PROJ_ID}) in c.calls


def test_agent_send_and_events(use_client, console, capsys):  # noqa: F811
    turn = {"run": RUN_OBJ, "reply": "Done."}
    c = use_client(FakeClient(agent_send_message=turn, agent_events_page=TIMELINE))
    assert cli.main(["agent", "send", CONV, "make", "a", "video", "--no-wait", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == turn
    assert c.calls[0] == ("agent_send_message", (CONV, "make a video"), {"wait": False})

    assert cli.main(["agent", "events", CONV, "--after", "2", "--limit", "50", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == TIMELINE
    assert c.calls[1] == ("agent_events_page", (CONV,), {"after": 2, "limit": 50})


def test_agent_runs_list_show_cancel_and_interrupt(use_client, console, capsys):  # noqa: F811
    interrupted = {**RUN_OBJ, "status": "stopped", "interrupted_at": "2026-12-01T10:00:05Z"}
    c = use_client(FakeClient(agent_runs=[RUN_OBJ], agent_interrupt_run=interrupted))

    assert cli.main(["agent", "runs", "list", CONV]) == 0
    assert RUN_ID in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "runs", "list", CONV, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [RUN_OBJ]

    assert cli.main(["agent", "runs", "show", CONV, RUN_ID]) == 0
    assert "end_turn" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "runs", "show", CONV, RUN_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == RUN_OBJ

    assert cli.main(["agent", "runs", "show", CONV, "missing-run", "--json"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not found" in captured.err

    assert cli.main(["agent", "runs", "cancel", CONV, RUN_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == interrupted

    assert cli.main(["agent", "interrupt", CONV, RUN_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == interrupted
    assert c.calls.count(("agent_interrupt_run", (CONV, RUN_ID), {})) == 2


def test_agent_steer_and_answer(use_client, console, capsys):  # noqa: F811
    steered = {**RUN_OBJ, "steers_waiting": 1}
    answered = {"run": RUN_OBJ, "reply": "Continued."}
    c = use_client(FakeClient(agent_steer_run=steered, agent_answer_run=answered))

    assert cli.main(["agent", "steer", CONV, RUN_ID, "make", "it", "shorter"]) == 0
    assert "steers_waiting=1" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "steer", CONV, RUN_ID, "keep", "bold", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == steered

    assert cli.main(["agent", "answer", CONV, RUN_ID, "--approve", "--no-wait", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == answered
    assert cli.main(["agent", "answer", CONV, RUN_ID, "--deny"]) == 0
    assert "denied" in _out(console)
    assert ("agent_answer_run", (CONV, RUN_ID, True), {"wait": False}) in c.calls
    assert ("agent_answer_run", (CONV, RUN_ID, False), {"wait": True}) in c.calls


def test_agent_actions_outcomes_and_trace(use_client, console, capsys):  # noqa: F811
    cancelled = {**OUTCOME_OBJ, "status": "cancelled", "reason": "the user cancelled it"}
    c = use_client(
        FakeClient(
            agent_actions=[ACTION_OBJ],
            agent_outcomes_list=[OUTCOME_OBJ],
            agent_cancel_outcome=cancelled,
            agent_trace_list=TRACE_WITH_VIDEO,
        )
    )
    assert cli.main(["agent", "actions", CONV, "--run-id", RUN_ID, "--limit", "50", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [ACTION_OBJ]
    assert c.calls[0] == ("agent_actions", (CONV,), {"run_id": RUN_ID, "limit": 50})

    assert cli.main(["agent", "outcomes", "list", CONV, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [OUTCOME_OBJ]
    assert cli.main(["agent", "outcomes", "cancel", CONV, OUTCOME_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == cancelled

    assert cli.main(["agent", "trace", CONV, "--limit", "5"]) == 0
    assert "create_job" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "trace", CONV, "--limit", "5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == TRACE_WITH_VIDEO


def test_agent_grants_list_and_set(use_client, console, capsys):  # noqa: F811
    updated = {**CONVERSATION, "granted_tools": ["cancel_job", "delete_draft"]}
    cleared = {**CONVERSATION, "granted_tools": []}
    c = use_client(FakeClient(agent_conversation=CONVERSATION_DETAIL, agent_set_grants=updated))

    assert cli.main(["agent", "grants", "list", CONV]) == 0
    assert "cancel_job" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "grants", "list", CONV, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"conversation_id": CONV, "granted_tools": ["cancel_job"]}

    assert cli.main(["agent", "grants", "set", CONV, "cancel_job", "delete_draft", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == updated
    assert ("agent_set_grants", (CONV, ["cancel_job", "delete_draft"]), {}) in c.calls

    c2 = use_client(FakeClient(agent_set_grants=cleared))
    assert cli.main(["agent", "grants", "set", CONV, "--clear", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == cleared
    assert c2.calls == [("agent_set_grants", (CONV, []), {})]

    # Validation errors return non-zero without calling API
    c3 = use_client(FakeClient(agent_set_grants=cleared))
    assert cli.main(["agent", "grants", "set", CONV]) == 1
    assert cli.main(["agent", "grants", "set", CONV, "cancel_job", "--clear"]) == 1
    assert c3.calls == []


def test_agent_tool_modes_list_and_set(use_client, console, capsys):  # noqa: F811
    updated = {**CONVERSATION, "tool_modes": {"create_job": "ask", "cancel_job": "check_first"}, "approved_tools": []}
    c = use_client(FakeClient(agent_conversation=CONVERSATION_DETAIL, agent_set_tool_modes=updated))

    assert cli.main(["agent", "tool-modes", "list", CONV]) == 0
    out = _out(console)
    assert "create_job" in out and "ask" in out
    capsys.readouterr()
    assert cli.main(["agent", "tool-modes", "list", CONV, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "conversation_id": CONV,
        "tool_modes": {"create_job": "ask"},
        "approved_tools": ["create_job"],
    }

    assert cli.main(["agent", "tool-modes", "set", CONV, "create_job=ask", "cancel_job=check_first", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == updated
    assert ("agent_set_tool_modes", (CONV, {"create_job": "ask", "cancel_job": "check_first"}), {}) in c.calls

    c_clear = use_client(FakeClient(agent_set_tool_modes={**CONVERSATION, "tool_modes": {}}))
    assert cli.main(["agent", "tool-modes", "set", CONV, "--clear", "--json"]) == 0
    assert c_clear.calls == [("agent_set_tool_modes", (CONV, {}), {})]

    # Bad mode is rejected before HTTP call
    c_bad = use_client(FakeClient(agent_set_tool_modes=updated))
    assert cli.main(["agent", "tool-modes", "set", CONV, "create_job=invalid"]) == 1
    assert "invalid tool mode" in capsys.readouterr().err
    assert c_bad.calls == []


def test_agent_memory_list_add_delete(use_client, console, capsys, monkeypatch):  # noqa: F811
    c = use_client(
        FakeClient(
            agent_memory_list=[NOTE_OBJ],
            agent_memory_add=NOTE_OBJ,
            agent_memory_delete=NOTE_OBJ,
        )
    )
    assert cli.main(["agent", "memory", "list"]) == 0
    assert "Keep videos under 30 seconds" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "memory", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [NOTE_OBJ]

    assert cli.main(["agent", "memory", "add", "Keep", "videos", "under", "30", "seconds", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == NOTE_OBJ
    assert ("agent_memory_add", ("Keep videos under 30 seconds",), {}) in c.calls

    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt with --yes or non-TTY"))
    assert cli.main(["agent", "memory", "delete", NOTE_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == NOTE_OBJ
    # Non-TTY without --yes never prompts and refuses to delete
    monkeypatch.setattr(cli_agent_admin, "_is_tty", lambda: False)
    deletes = sum(1 for call in c.calls if call[0] == "agent_memory_delete")
    assert cli.main(["agent", "memory", "delete", NOTE_ID]) == 1
    assert "pass --yes" in capsys.readouterr().err
    assert sum(1 for call in c.calls if call[0] == "agent_memory_delete") == deletes


def test_agent_schedules_full_lifecycle(use_client, console, capsys, monkeypatch):  # noqa: F811
    paused = {**SCHEDULE_OBJ, "status": "paused"}
    cancelled = {**SCHEDULE_OBJ, "status": "cancelled", "next_run_at": None}
    c = use_client(
        FakeClient(
            agent_schedules=[SCHEDULE_OBJ],
            agent_schedule=SCHEDULE_OBJ,
            agent_schedule_create=SCHEDULE_OBJ,
            agent_schedule_pause=paused,
            agent_schedule_resume=SCHEDULE_OBJ,
            agent_schedule_cancel=cancelled,
            agent_schedule_occurrences=[OCCURRENCE_OBJ],
        )
    )

    assert cli.main(["agent", "schedules", "list"]) == 0
    assert "Morning tides" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "schedules", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [SCHEDULE_OBJ]

    assert cli.main(["agent", "schedules", "show", SCHED_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SCHEDULE_OBJ

    assert (
        cli.main(
            [
                "agent",
                "schedules",
                "create",
                "--name",
                "Morning tides",
                "--prompt",
                "Make a video about tides",
                "--cron",
                "0 9 * * 1-5",
                "--time-zone",
                "America/Denver",
                "--missed-policy",
                "skip",
                "--grant",
                "cancel_job",
                "--max-usd-per-run",
                "0.1",
                "--max-paid-actions",
                "1",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == SCHEDULE_OBJ
    create_call = next(call for call in c.calls if call[0] == "agent_schedule_create")
    assert create_call[1][0] == {
        "name": "Morning tides",
        "prompt": "Make a video about tides",
        "mode": "cron",
        "cron": "0 9 * * 1-5",
        "time_zone": "America/Denver",
        "missed_policy": "skip",
        "granted_tools": ["cancel_job"],
        "max_usd_per_run": 0.1,
        "max_paid_actions": 1,
    }

    assert cli.main(["agent", "schedules", "pause", SCHED_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == paused
    assert cli.main(["agent", "schedules", "resume", SCHED_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == SCHEDULE_OBJ
    assert cli.main(["agent", "schedules", "occurrences", SCHED_ID, "--limit", "10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [OCCURRENCE_OBJ]

    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not prompt with --yes"))
    assert cli.main(["agent", "schedules", "delete", SCHED_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == cancelled
    assert cli.main(["agent", "schedules", "cancel", SCHED_ID, "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == cancelled


def test_agent_alerts_list_and_read(use_client, console, capsys):  # noqa: F811
    read_alert = {**ALERT_OBJ, "read_at": "2026-12-01T16:10:00Z"}
    c = use_client(FakeClient(agent_alerts=[ALERT_OBJ], agent_alert_read=read_alert))

    assert cli.main(["agent", "alerts", "list", "--unread"]) == 0
    assert "budget reached" in _out(console)
    capsys.readouterr()
    assert cli.main(["agent", "alerts", "list", "--unread", "--limit", "10", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [ALERT_OBJ]
    assert ("agent_alerts", (), {"unread": True, "limit": 10}) in c.calls

    assert cli.main(["agent", "alerts", "read", ALERT_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == read_alert


def test_agent_costs_via_http(use_client, console, capsys):  # noqa: F811
    c = use_client(FakeClient(agent_costs=COSTS_OBJ))
    assert cli.main(["agent", "costs", "--month", "2026-12"]) == 0
    out = _out(console)
    assert "2026-12" in out and "$0.0125" in out
    capsys.readouterr()
    assert cli.main(["agent", "costs", "--month", "2026-12", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == COSTS_OBJ
    assert c.calls == [
        ("agent_costs", (), {"month": "2026-12"}),
        ("agent_costs", (), {"month": "2026-12"}),
    ]


@pytest.mark.parametrize(
    ("argv", "method"),
    [
        (["agent", "status", "--json"], "agent_status"),
        (["agent", "tools", "--json"], "agent_tools"),
        (["agent", "costs", "--json"], "agent_costs"),
        (["agent", "conversations", "list", "--json"], "agent_conversations"),
        (["agent", "conversations", "show", CONV, "--json"], "agent_conversation"),
        (["agent", "runs", "list", CONV, "--json"], "agent_runs"),
        (["agent", "interrupt", CONV, RUN_ID, "--json"], "agent_interrupt_run"),
        (["agent", "steer", CONV, RUN_ID, "hi", "--json"], "agent_steer_run"),
        (["agent", "grants", "set", CONV, "cancel_job", "--json"], "agent_set_grants"),
        (["agent", "tool-modes", "set", CONV, "create_job=ask", "--json"], "agent_set_tool_modes"),
        (["agent", "memory", "list", "--json"], "agent_memory_list"),
        (["agent", "memory", "delete", NOTE_ID, "--yes", "--json"], "agent_memory_delete"),
        (["agent", "schedules", "list", "--json"], "agent_schedules"),
        (["agent", "schedules", "delete", SCHED_ID, "--yes", "--json"], "agent_schedule_cancel"),
        (["agent", "alerts", "list", "--json"], "agent_alerts"),
    ],
)
def test_agent_commands_return_nonzero_on_client_error(use_client, console, capsys, argv, method):  # noqa: F811
    use_client(FakeClient(**{method: ClientError("HTTP 503: agent unavailable", status=503)}))
    assert cli.main(argv) == 8
    captured = capsys.readouterr()
    assert captured.out == ""
    err = json.loads(captured.err)["error"]
    assert err["status"] == 503
    assert "HTTP 503: agent unavailable" in err["message"]


# ---------- Client HTTP request shape verification ----------


def test_client_agent_suite_http_requests():
    seen: list[tuple[str, str, dict, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, dict(request.url.params), body))
        return httpx.Response(200, json={"ok": True})

    http = httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))
    c = Client(ClientConfig("http://api", "k"), http=http)

    c.agent_create_conversation(title="T", project_id=PROJ_ID)
    c.agent_conversations(limit=15)
    c.agent_conversation(CONV)
    c.agent_send_message(CONV, "hello", wait=True)
    c.agent_events_page(CONV, after=5, limit=100)
    c.agent_runs(CONV, limit=25)
    c.agent_interrupt_run(CONV, RUN_ID)
    c.agent_steer_run(CONV, RUN_ID, "shorter")
    c.agent_answer_run(CONV, RUN_ID, True, wait=True)
    c.agent_actions(CONV, run_id=RUN_ID, limit=50)
    c.agent_outcomes_list(CONV, limit=10)
    c.agent_cancel_outcome(CONV, OUTCOME_ID)
    c.agent_set_grants(CONV, ["cancel_job"])
    c.agent_set_tool_modes(CONV, {"create_job": "ask"})
    c.agent_tools(conversation_id=CONV)
    c.agent_costs(month="2026-12")
    c.agent_trace_list(CONV, limit=5)
    c.agent_memory_list()
    c.agent_memory_add("short videos")
    c.agent_memory_delete(NOTE_ID)
    c.agent_schedule_create({"name": "Daily", "prompt": "go", "mode": "cron", "cron": "0 9 * * *", "time_zone": "UTC"})
    c.agent_schedules(limit=10)
    c.agent_schedule(SCHED_ID)
    c.agent_schedule_pause(SCHED_ID)
    c.agent_schedule_resume(SCHED_ID)
    c.agent_schedule_cancel(SCHED_ID)
    c.agent_schedule_occurrences(SCHED_ID, limit=20)
    c.agent_alerts(unread=True, limit=10)
    c.agent_alert_read(ALERT_ID)

    assert seen == [
        ("POST", "/v1/agent/conversations", {}, {"title": "T", "project_id": PROJ_ID}),
        ("GET", "/v1/agent/conversations", {"limit": "15"}, None),
        ("GET", f"/v1/agent/conversations/{CONV}", {}, None),
        ("POST", f"/v1/agent/conversations/{CONV}/messages", {"wait": "true"}, {"text": "hello"}),
        ("GET", f"/v1/agent/conversations/{CONV}/events", {"after": "5", "limit": "100"}, None),
        ("GET", f"/v1/agent/conversations/{CONV}/runs", {"limit": "25"}, None),
        ("POST", f"/v1/agent/conversations/{CONV}/runs/{RUN_ID}/interrupt", {}, None),
        ("POST", f"/v1/agent/conversations/{CONV}/runs/{RUN_ID}/steer", {}, {"text": "shorter"}),
        ("POST", f"/v1/agent/conversations/{CONV}/runs/{RUN_ID}/answer", {"wait": "true"}, {"approve": True}),
        ("GET", f"/v1/agent/conversations/{CONV}/actions", {"limit": "50", "run_id": RUN_ID}, None),
        ("GET", f"/v1/agent/conversations/{CONV}/outcomes", {"limit": "10"}, None),
        ("POST", f"/v1/agent/conversations/{CONV}/outcomes/{OUTCOME_ID}/cancel", {}, None),
        ("PUT", f"/v1/agent/conversations/{CONV}/grants", {}, {"tools": ["cancel_job"]}),
        ("PUT", f"/v1/agent/conversations/{CONV}/tool-modes", {}, {"modes": {"create_job": "ask"}}),
        ("GET", "/v1/agent/tools", {"conversation_id": CONV}, None),
        ("GET", "/v1/agent/costs", {"month": "2026-12"}, None),
        ("GET", f"/v1/agent/conversations/{CONV}/trace", {"limit": "5"}, None),
        ("GET", "/v1/agent/memory", {}, None),
        ("POST", "/v1/agent/memory", {}, {"text": "short videos"}),
        ("DELETE", f"/v1/agent/memory/{NOTE_ID}", {}, None),
        (
            "POST",
            "/v1/agent/schedules",
            {},
            {"name": "Daily", "prompt": "go", "mode": "cron", "cron": "0 9 * * *", "time_zone": "UTC"},
        ),
        ("GET", "/v1/agent/schedules", {"limit": "10"}, None),
        ("GET", f"/v1/agent/schedules/{SCHED_ID}", {}, None),
        ("POST", f"/v1/agent/schedules/{SCHED_ID}/pause", {}, None),
        ("POST", f"/v1/agent/schedules/{SCHED_ID}/resume", {}, None),
        ("POST", f"/v1/agent/schedules/{SCHED_ID}/cancel", {}, None),
        ("GET", f"/v1/agent/schedules/{SCHED_ID}/occurrences", {"limit": "20"}, None),
        ("GET", "/v1/agent/alerts", {"limit": "10", "unread": "true"}, None),
        ("POST", f"/v1/agent/alerts/{ALERT_ID}/read", {}, None),
    ]


def test_every_agent_router_route_is_documented_in_cli_md():
    import video_studio.api  # noqa: F401  (must load before agent_api due to shared TenantId/DbSession)
    from video_studio import agent_api, agent_cost_api, agent_memory_api, agent_schedule_api

    cli_doc = (Path(__file__).resolve().parents[1] / "docs" / "CLI.md").read_text(encoding="utf-8")
    routes = []
    for mod in (agent_api, agent_cost_api, agent_memory_api, agent_schedule_api):
        for route in mod.router.routes:
            methods = sorted(m for m in (route.methods or set()) if m not in {"HEAD", "OPTIONS"})
            for method in methods:
                routes.append(f"{method} {route.path}")
    assert len(routes) == 30
    missing = [r for r in routes if f"`{r}`" not in cli_doc]
    assert missing == [], f"agent routes missing from docs/CLI.md coverage table: {missing}"
