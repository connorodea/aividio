"""CLI tests for `video-studio style-bible create|list|show|edit|use|delete`."""

import json

import pytest
from rich.console import Console

from video_studio import cli
from video_studio.client import ClientError

BIBLE = {
    "id": "11111111-1111-4111-8111-111111111111",
    "name": "NightDesk",
    "kind": "style_bible",
    "version": 1,
    "latest_version": 1,
    "active": True,
    "style_id": "pixel_art",
    "config": {
        "version": 1,
        "active": True,
        "style_id": "pixel_art",
        "format": {"width": 1920, "height": 1080, "fps": 30},
        "text_rules": {"narrator_max_words": 8},
        "notes": "dark cozy stage",
    },
    "created_at": "2026-12-12T00:00:00+00:00",
    "updated_at": "2026-12-12T00:00:00+00:00",
}


class FakeBibleClient:
    def __init__(self, **replies):
        self.replies = replies
        self.calls: list[tuple[str, tuple, dict]] = []

    def _reply(self, _method, *args, **kwargs):
        self.calls.append((_method, args, kwargs))
        val = self.replies.get(_method, BIBLE)
        if isinstance(val, Exception):
            raise val
        return val

    def create_style_bible(self, name, **kw):
        return self._reply("create_style_bible", name, **kw)

    def style_bibles(self):
        return self._reply("style_bibles")

    def active_style_bible(self):
        return self._reply("active_style_bible")

    def style_bible(self, ref, **kw):
        return self._reply("style_bible", ref, **kw)

    def edit_style_bible(self, ref, **kw):
        return self._reply("edit_style_bible", ref, **kw)

    def use_style_bible(self, ref):
        return self._reply("use_style_bible", ref)

    def delete_style_bible(self, ref):
        return self._reply("delete_style_bible", ref)


@pytest.fixture
def env(monkeypatch):
    c = Console(width=200, color_system=None, force_terminal=False, record=True)
    monkeypatch.setattr(cli, "_console", lambda: c)

    def mount(**replies):
        fake = FakeBibleClient(**replies)
        monkeypatch.setattr(cli, "_client", lambda: fake)
        return fake, c

    return mount


def test_style_bible_create_json_and_set_overrides(env, capsys):
    fake, _ = env()
    rc = cli.main(
        [
            "style-bible",
            "create",
            "NightDesk",
            "--style",
            "pixel_art",
            "--set",
            "text_rules.narrator_max_words=6",
            "--activate",
            "--json",
        ]
    )
    assert rc == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["name"] == "NightDesk"
    assert fake.calls == [
        (
            "create_style_bible",
            ("NightDesk",),
            {"style_id": "pixel_art", "config": {"text_rules": {"narrator_max_words": 6}}, "activate": True},
        )
    ]


def test_style_bible_list_human_and_json(env, capsys):
    fake, console = env(style_bibles=[BIBLE])
    assert cli.main(["style-bible", "list"]) == 0
    assert "NightDesk" in console.export_text()
    capsys.readouterr()

    assert cli.main(["style-bible", "list", "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert len(parsed) == 1 and parsed[0]["id"] == BIBLE["id"]
    assert len(fake.calls) == 2


def test_style_bible_show_by_ref_and_active(env, capsys):
    fake, _ = env()
    assert cli.main(["style-bible", "show", "NightDesk", "--version", "1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == 1
    assert fake.calls[-1] == ("style_bible", ("NightDesk",), {"version": 1})

    assert cli.main(["style-bible", "show", "--active", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is True
    assert fake.calls[-1] == ("active_style_bible", (), {})


def test_style_bible_edit_use_delete_and_errors(env, capsys):
    fake, _ = env(edit_style_bible={**BIBLE, "version": 2})
    rc = cli.main(["style-bible", "edit", "NightDesk", "--style", "ink_wash", "--notes", "v2", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["version"] == 2
    assert fake.calls[-1] == (
        "edit_style_bible",
        ("NightDesk",),
        {"name": None, "config": {"notes": "v2"}, "replace": False, "rewrite_for_style": "ink_wash"},
    )

    assert cli.main(["style-bible", "use", "NightDesk", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is True

    assert cli.main(["style-bible", "delete", "NightDesk", "--yes", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == BIBLE["id"]

    # Edit with no changes returns non-zero
    assert cli.main(["style-bible", "edit", "NightDesk"]) == 1
    assert "provide at least one edit" in capsys.readouterr().err

    # API error returns semantic non-zero exit code
    from video_studio import cli_output

    env(style_bible=ClientError("HTTP 404: style bible not found", status=404))
    assert cli.main(["style-bible", "show", "missing", "--json"]) == cli_output.EXIT_NOT_FOUND
    assert "404" in capsys.readouterr().err
