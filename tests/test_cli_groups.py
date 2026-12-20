"""The command-group seam (CLI-00): groups in video_studio/cli_<name>.py, named in cli.GROUP_MODULES, add their own
sub-commands through register(sub) and are dispatched like built-in commands. `fonts show` (CLI-08) is the first."""

import sys
import types

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

FONT = {
    "id": "5b0c1d2e-0000-4000-8000-000000000001",
    "name": "Brand Sans",
    "filename": "brand.ttf",
    "format": "ttf",
    "family": "Brand Sans",
    "size_bytes": 48_000,
    "sha256": "ab" * 32,
    "license_attestation": "We bought a desktop + video license",
    "created_at": "2026-11-06T10:00:00",
}


def test_group_module_is_registered_and_dispatched(monkeypatch, console):  # noqa: F811
    ran = []

    def _hello(args):
        ran.append(args.name)
        cli._console().print(f"hello {args.name}")
        return 7

    def register(sub):
        p = sub.add_parser("hello", help="say hello")
        p.add_argument("name")
        p.set_defaults(func=_hello)

    monkeypatch.setitem(sys.modules, "video_studio.cli_fakegroup", types.SimpleNamespace(register=register))
    monkeypatch.setattr(cli, "GROUP_MODULES", ("fakegroup",))
    assert cli.main(["hello", "bees"]) == 7
    assert ran == ["bees"]
    assert "hello bees" in _out(console)


def test_every_listed_group_imports_and_has_register():
    import importlib

    assert cli.GROUP_MODULES
    for name in cli.GROUP_MODULES:
        assert callable(importlib.import_module(f"video_studio.cli_{name}").register)


def _install_newgrp(monkeypatch, ran):
    def _x(args):
        ran.append(args.newgrp_cmd)
        return 0

    def register(sub):
        g = cli.subcommands(sub, "newgrp", help="a new group")
        g.add_parser("x").set_defaults(func=_x)

    monkeypatch.setitem(sys.modules, "video_studio.cli_newgrp", types.SimpleNamespace(register=register))
    monkeypatch.setattr(cli, "GROUP_MODULES", ("newgrp",))


def test_new_group_created_by_subcommands_dispatches(monkeypatch):
    ran = []
    _install_newgrp(monkeypatch, ran)
    assert cli.main(["newgrp", "x"]) == 0
    assert ran == ["x"]


def test_new_group_without_subcommand_exits_2(monkeypatch, capsys):
    _install_newgrp(monkeypatch, [])
    with pytest.raises(SystemExit) as exc:
        cli.main(["newgrp"])
    assert exc.value.code == 2
    assert "COMMAND" in capsys.readouterr().err


def _top_level():
    import argparse

    return argparse.ArgumentParser().add_subparsers(dest="cmd")


def test_subcommands_on_a_leaf_command_raises():
    sub = _top_level()
    sub.add_parser("login")
    with pytest.raises(ValueError, match="login"):
        cli.subcommands(sub, "login")


def test_subcommands_hyphenated_name_gets_underscore_dest():
    sub = _top_level()
    action = cli.subcommands(sub, "my-group", help="h")
    assert action.dest == "my_group_cmd"
    assert action.metavar == "COMMAND"
    assert cli.subcommands(sub, "other", metavar="THING").metavar == "THING"


def test_fonts_help_mentions_show(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "list, upload (TTF/OTF), show or delete" in " ".join(capsys.readouterr().out.split())


def test_fonts_show_prints_one_font(console, use_client):  # noqa: F811
    c = use_client(FakeClient(get_font=FONT))
    assert cli.main(["fonts", "show", FONT["id"]]) == 0
    assert c.calls == [("get_font", (FONT["id"],), {})]
    out = _out(console)
    for text in (FONT["id"], "Brand Sans", "brand.ttf", "ttf", "48000", "ab" * 32, "desktop + video license"):
        assert text in out


def test_fonts_show_unknown_id_is_an_error(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(get_font=ClientError("HTTP 404: caption font not found", status=404)))
    assert cli.main(["fonts", "show", "nope"]) == 4
    assert "HTTP 404: caption font not found" in capsys.readouterr().err


def test_existing_fonts_subcommands_still_work(console, use_client):  # noqa: F811
    c = use_client(FakeClient(caption_fonts=[FONT]))
    assert cli.main(["fonts", "list"]) == 0
    assert c.calls == [("caption_fonts", (), {})]


def test_existing_commands_still_parse():
    with pytest.raises(SystemExit) as exc:
        cli.main(["make", "--help"])
    assert exc.value.code == 0


def test_main_and_group_commands_coexist_after_merge(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    for cmd in ("fish-agent", "drafts", "assets", "uploads", "webhooks", "account", "doctor"):
        assert cmd in help_out

    for argv in (
        ["fish-agent", "--help"],
        ["drafts", "--help"],
        ["channels", "--help"],
    ):
        with pytest.raises(SystemExit) as exc:
            cli.main(argv)
        assert exc.value.code == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        cli.main(["caption", "--help"])
    assert exc.value.code == 0
    assert "--silence-pace" in capsys.readouterr().out
