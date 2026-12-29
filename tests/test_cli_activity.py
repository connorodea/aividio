"""Live terminal activity stays literal, pauses for choices, and never pollutes machine output."""

from io import StringIO

import pytest
from rich.console import Console

from tests.test_cli_agent import CONV, RUN, FakeAgent, _event
from video_studio import cli_agent
from video_studio.cli_activity import AgentActivity


def test_non_terminal_and_disabled_activity_emit_nothing():
    for terminal, enabled in ((False, True), (True, False)):
        output = StringIO()
        console = Console(file=output, force_terminal=terminal, width=60)
        with AgentActivity(console, enabled=enabled) as activity:
            activity.started("a", "read video")
            activity.finished_action("a")
        assert output.getvalue() == ""


def test_activity_renders_actual_action_count_without_percentage(monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    output = StringIO()
    console = Console(file=output, force_terminal=True, width=90, color_system=None)
    with AgentActivity(console) as activity:
        activity.started("a", "read video")
        activity.finished_action("a")
        activity.finished_action("a")
        activity.started("b", "export video")
        activity.progress.refresh()
    rendered = output.getvalue()
    assert "Running export video" in rendered
    assert "1 action complete" in rendered
    assert "%" not in rendered
    assert activity.completed == 1


def test_approval_pauses_live_status_before_reading_a_choice(monkeypatch):
    order = []
    original_pause = AgentActivity.pause

    def paused(self):
        order.append("paused")
        return original_pause(self)

    def answer(prompt):
        assert order == ["paused"]
        order.append("choice")
        return "n"

    monkeypatch.setattr(AgentActivity, "pause", paused)
    monkeypatch.setattr(cli_agent, "_read_line", answer)
    client = FakeAgent(
        timeline=[
            _event(1, RUN, "waiting", asks=[{"id": "a", "name": "delete_draft"}]),
            _event(2, RUN, "run_finished", status="succeeded", stop_reason="end_turn"),
        ]
    )
    console = Console(file=StringIO())
    _, result = cli_agent._follow(client, console, CONV, RUN, 0)
    assert result["status"] == "succeeded"
    assert client.answers == [(CONV, RUN, False)]
    assert order == ["paused", "choice"]


def test_live_display_stops_when_event_request_fails(monkeypatch):
    stopped = []
    original_exit = AgentActivity.__exit__

    def stop(self, *exc):
        stopped.append(True)
        original_exit(self, *exc)

    monkeypatch.setattr(AgentActivity, "__exit__", stop)

    class BrokenAgent:
        def agent_events(self, *args, **kwargs):
            raise OSError("connection lost")

    with pytest.raises(OSError, match="connection lost"):
        cli_agent._follow(BrokenAgent(), Console(file=StringIO()), CONV, RUN, 0)
    assert stopped == [True]


def test_activity_treats_tool_names_as_literal_text():
    console = Console(file=StringIO(), force_terminal=False)
    with AgentActivity(console) as activity:
        activity.started("a", "[red]literal[/red]\nnext")
        assert activity.label == "Running [red]literal[/red] next"
