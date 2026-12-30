"""Tests for the interactive shell (aividio bare invocation → REPL)."""

from __future__ import annotations

import pytest

from aividio.cli import shell
from aividio.cli.app import app


class TestParseLine:
    def test_simple(self):
        assert shell.parse_line("production doctor") == ["production", "doctor"]

    def test_quotes(self):
        assert shell.parse_line('production run config.yml --topic "the shadow"') == [
            "production", "run", "config.yml", "--topic", "the shadow",
        ]

    def test_empty(self):
        assert shell.parse_line("") == []


class TestShouldEnterShell:
    def test_env_kill_switch(self, monkeypatch):
        monkeypatch.setenv("AIVIDIO_NO_SHELL", "1")
        assert shell.should_enter_shell() is False

    def test_non_tty_stdin(self, mocker, monkeypatch):
        monkeypatch.delenv("AIVIDIO_NO_SHELL", raising=False)
        mocker.patch.object(shell.sys.stdin, "isatty", return_value=False)
        mocker.patch.object(shell.sys.stdout, "isatty", return_value=True)
        assert shell.should_enter_shell() is False

    def test_tty(self, mocker, monkeypatch):
        monkeypatch.delenv("AIVIDIO_NO_SHELL", raising=False)
        mocker.patch.object(shell.sys.stdin, "isatty", return_value=True)
        mocker.patch.object(shell.sys.stdout, "isatty", return_value=True)
        assert shell.should_enter_shell() is True


class TestDetectProgName:
    def test_filmfusion(self, mocker):
        mocker.patch.object(shell.sys, "argv", ["/usr/local/bin/filmfusion"])
        assert shell.detect_prog_name() == "filmfusion"

    def test_fallback(self, mocker):
        mocker.patch.object(shell.sys, "argv", ["pytest"])
        assert shell.detect_prog_name() == "aividio"


class TestCommandTree:
    def test_root_group_lists_groups(self):
        group = shell.get_root_group(app)
        names = dict(shell.list_items(group))
        assert "production" in names
        assert "generate" in names
        assert "worker" in names
        assert "shell" in names

    def test_flat_paths_for_completion(self):
        paths = shell.flat_command_paths(shell.get_root_group(app))
        assert "production" in paths
        assert "production doctor" in paths
        assert "production run" in paths
        assert "shell" in paths


class TestPromptCommandArgs:
    def _bootstrap_command(self):
        return shell.get_root_group(app).commands["production"].commands["bootstrap"]

    def test_prompts_required_argument_and_options(self, monkeypatch):
        answers = iter([
            "https://youtu.be/spd2NZKm0kw",  # reference_url argument
            "demo-channel",                  # --slug
            "Demo Channel",                  # --name
        ])
        monkeypatch.setattr(shell, "_ask", lambda name, help_text: next(answers))
        monkeypatch.setattr(shell, "_confirm", lambda name, help_text: True)
        argv = shell.prompt_command_args(self._bootstrap_command(), ["production", "bootstrap"])
        assert argv == [
            "production", "bootstrap",
            "https://youtu.be/spd2NZKm0kw",
            "--slug", "demo-channel",
            "--name", "Demo Channel",
        ]

    def test_optional_defaults_are_not_prompted(self, monkeypatch):
        answers = iter([
            "https://youtu.be/spd2NZKm0kw",
            "demo-channel",
            "Demo Channel",
        ])
        monkeypatch.setattr(shell, "_ask", lambda name, help_text: next(answers))
        argv = shell.prompt_command_args(self._bootstrap_command(), ["production", "bootstrap"])
        assert "--niche" not in argv          # has a default ("documentary")
        assert "--force" not in argv          # flag with default False, not required
        assert "--analyze" not in argv        # flag default True

    def test_run_only_requires_config_argument(self, monkeypatch):
        run = shell.get_root_group(app).commands["production"].commands["run"]
        monkeypatch.setattr(shell, "_ask", lambda name, help_text: "channels/x/config.yml")
        argv = shell.prompt_command_args(run, ["production", "run"])
        assert argv == ["production", "run", "channels/x/config.yml"]


class TestDispatch:
    def test_dispatch_runs_command_without_exit(self):
        shell.dispatch(app, ["--version"], "aividio")

    def test_dispatch_usage_error_does_not_raise(self, capsys):
        shell.dispatch(app, ["production", "run"], "aividio")  # missing required arg
        assert "Missing" in capsys.readouterr().out

    def test_dispatch_unknown_command_does_not_raise(self, capsys):
        shell.dispatch(app, ["no-such-command"], "aividio")
        assert "No such command" in capsys.readouterr().out


class TestRunShellLoop:
    def test_scripts_inputs_and_dispatches(self, monkeypatch, tmp_path):
        monkeypatch.setattr(shell, "HISTORY_PATH", tmp_path / "hist")
        lines = iter(["production doctor", "help", "exit"])
        monkeypatch.setattr(shell.click, "prompt", lambda *a, **kw: next(lines))
        dispatched: list[list[str]] = []
        monkeypatch.setattr(shell, "dispatch", lambda app_, argv, prog: dispatched.append(argv))

        shell.run_shell(app, prog_name="filmfusion")

        assert dispatched == [["production", "doctor"], ["--help"]]

    def test_quit_aliases_exit(self, monkeypatch, tmp_path):
        monkeypatch.setattr(shell, "HISTORY_PATH", tmp_path / "hist")
        lines = iter(["q"])
        monkeypatch.setattr(shell.click, "prompt", lambda *a, **kw: next(lines))
        dispatched: list[list[str]] = []
        monkeypatch.setattr(shell, "dispatch", lambda app_, argv, prog: dispatched.append(argv))

        shell.run_shell(app, prog_name="aividio")

        assert dispatched == []

    def test_eof_exits_cleanly(self, monkeypatch, tmp_path):
        monkeypatch.setattr(shell, "HISTORY_PATH", tmp_path / "hist")

        def _raise_eof(*a, **kw):
            raise EOFError

        monkeypatch.setattr(shell.click, "prompt", _raise_eof)
        shell.run_shell(app, prog_name="aividio")  # must not raise
