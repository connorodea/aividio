"""Tests for the Jev Ultrafast browser-agent adapter (lazy, key-gated)."""

from __future__ import annotations

import sys
import types

import pytest

from aividio.agent.browser import BrowserAgentError, run_browser_task


def _fake_jev_module(mocker) -> types.ModuleType:
    mod = types.ModuleType("jev_ultrafast")
    mod.Agent = mocker.MagicMock()
    sys.modules["jev_ultrafast"] = mod
    return mod


class TestEnvGuard:
    def test_missing_key_raises_before_running(self, mocker, monkeypatch):
        monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
        _fake_jev_module(mocker)

        with pytest.raises(BrowserAgentError, match="TYPESAFE_API_KEY"):
            list(run_browser_task("https://example.com", "click the button"))

    def test_uninstalled_package_raises(self, mocker, monkeypatch):
        monkeypatch.setenv("TYPESAFE_API_KEY", "k")
        mocker.patch.dict(sys.modules, {"jev_ultrafast": None})

        with pytest.raises(BrowserAgentError, match="not installed"):
            list(run_browser_task("https://example.com", "click the button"))


class TestRunBrowserTask:
    def test_yields_steps_from_agent_states(self, mocker, monkeypatch):
        monkeypatch.setenv("TYPESAFE_API_KEY", "k")
        mod = _fake_jev_module(mocker)
        fake_agent = mocker.MagicMock()
        fake_agent.__enter__.return_value.run.return_value = [
            {
                "elapsed_ms": 12,
                "status": "running",
                "history": [{"action": "CLICK", "choice": "#cta", "confidence": 0.91}],
            },
            {"elapsed_ms": 25, "status": "done", "history": []},
        ]
        mod.Agent.return_value = fake_agent

        steps = list(run_browser_task("https://example.com", "sign up"))

        assert [s.status for s in steps] == ["running", "done"]
        assert steps[0].elapsed_ms == 12
        assert steps[0].action == "CLICK"
        assert steps[0].choice == "#cta"
        assert steps[0].confidence == 0.91
        assert steps[1].action is None

    def test_constructs_agent_with_screenshots_flag(self, mocker, monkeypatch):
        monkeypatch.setenv("TYPESAFE_API_KEY", "k")
        mod = _fake_jev_module(mocker)
        fake_agent = mocker.MagicMock()
        fake_agent.__enter__.return_value.run.return_value = []
        mod.Agent.return_value = fake_agent

        list(run_browser_task("https://example.com", "goal", screenshots=True))

        mod.Agent.assert_called_once_with("https://example.com", "goal", screenshots=True)

    def test_missing_history_defaults_to_none(self, mocker, monkeypatch):
        monkeypatch.setenv("TYPESAFE_API_KEY", "k")
        mod = _fake_jev_module(mocker)
        fake_agent = mocker.MagicMock()
        fake_agent.__enter__.return_value.run.return_value = [
            {"elapsed_ms": 0, "status": "blocked"},
        ]
        mod.Agent.return_value = fake_agent

        steps = list(run_browser_task("https://example.com", "goal"))

        assert steps[0].status == "blocked"
        assert steps[0].action is None and steps[0].choice is None


class TestBrowserCLI:
    def test_browser_help_exits_zero(self):
        from typer.testing import CliRunner

        from aividio.cli.app import app

        result = CliRunner().invoke(app, ["browser", "--help"])
        assert result.exit_code == 0
        assert "browser" in result.output.lower()

    def test_run_command_prints_agent_trace(self, mocker):
        from typer.testing import CliRunner

        from aividio.cli.app import app

        from aividio.agent.browser import BrowserStep

        mocker.patch(
            "aividio.agent.browser.run_browser_task",
            return_value=[BrowserStep(elapsed_ms=5, status="done")],
        )
        result = CliRunner().invoke(app, ["browser", "run", "https://example.com", "sign up"])
        assert result.exit_code == 0, result.output
        assert "done" in result.output

    def test_run_command_reports_missing_key(self, mocker):
        from typer.testing import CliRunner

        from aividio.cli.app import app
        from aividio.agent.browser import BrowserAgentError

        mocker.patch(
            "aividio.agent.browser.run_browser_task",
            side_effect=BrowserAgentError("TYPESAFE_API_KEY is not set."),
        )
        result = CliRunner().invoke(app, ["browser", "run", "https://example.com", "goal"])
        assert result.exit_code == 1
        assert "TYPESAFE_API_KEY" in result.output
