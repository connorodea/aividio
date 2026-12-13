"""`video-studio drafts` (CLI-01): create, list, show, edit, delete and render a script draft."""

import pytest

from tests.test_cli_more import (  # noqa: F401  (pytest fixtures)
    FakeClient,
    _job,
    _out,
    console,
    no_ffmpeg,
    use_client,
)
from video_studio import cli
from video_studio.client import ClientError

DID = "7a1c0000-0000-4000-8000-000000000001"
DRAFT = {
    "id": DID,
    "topic": "How bees make honey",
    "title": "Honey, made",
    "script": "[bees] Bees gather nectar from many flowers.\n\n[hive] They fan it into honey.",
    "style": "story",
    "provider": "fake",
    "job_id": None,
    "created_at": "2026-11-06T10:00:00",
    "updated_at": "2026-11-06T10:05:00",
}


def test_create_with_style_sends_topic_and_style(console, use_client):  # noqa: F811
    c = use_client(FakeClient(create_draft=DRAFT))
    assert cli.main(["drafts", "create", "How bees make honey", "--style", "story"]) == 0
    assert c.calls == [("create_draft", ("How bees make honey",), {"style": "story"})]
    out = _out(console)
    assert DID in out and "Honey, made" in out and "Bees gather nectar" in out


def test_create_with_script_file_stores_the_text(console, use_client, tmp_path):  # noqa: F811
    f = tmp_path / "s.txt"
    f.write_text("[bees] Bees gather nectar from many flowers.", encoding="utf-8")
    c = use_client(FakeClient(create_draft=DRAFT))
    assert cli.main(["drafts", "create", "Honey", "--script-file", str(f)]) == 0
    assert c.calls == [("create_draft", ("Honey",), {"script": "[bees] Bees gather nectar from many flowers."})]


def test_create_style_and_script_file_are_exclusive(use_client, tmp_path, capsys):  # noqa: F811
    f = tmp_path / "s.txt"
    f.write_text("x", encoding="utf-8")
    use_client(FakeClient())
    with pytest.raises(SystemExit) as exc:
        cli.main(["drafts", "create", "Honey", "--style", "story", "--script-file", str(f)])
    assert exc.value.code == 2


def test_create_rejects_an_unknown_style(use_client):  # noqa: F811
    use_client(FakeClient())
    with pytest.raises(SystemExit) as exc:
        cli.main(["drafts", "create", "Honey", "--style", "poem"])
    assert exc.value.code == 2


def test_create_missing_script_file_exits(use_client, tmp_path):  # noqa: F811
    use_client(FakeClient())
    with pytest.raises(SystemExit, match="cannot read script file"):
        cli.main(["drafts", "create", "Honey", "--script-file", str(tmp_path / "nope.txt")])


def test_create_client_error_is_exit_1(use_client, capsys):  # noqa: F811
    use_client(FakeClient(create_draft=ClientError("HTTP 422: medical", status=422)))
    assert cli.main(["drafts", "create", "Honey"]) == 7
    assert "HTTP 422: medical" in capsys.readouterr().err


def test_list_passes_limit_and_prints_rows(console, use_client):  # noqa: F811
    c = use_client(FakeClient(drafts=[DRAFT]))
    assert cli.main(["drafts", "list", "--limit", "7"]) == 0
    assert c.calls == [("drafts", (), {"limit": 7})]
    out = _out(console)
    assert DID in out and "Honey, made" in out


def test_list_default_limit_and_empty(console, use_client):  # noqa: F811
    c = use_client(FakeClient(drafts=[]))
    assert cli.main(["drafts", "list"]) == 0
    assert c.calls == [("drafts", (), {"limit": 50})]
    assert "no drafts" in _out(console).lower()


def test_list_client_error(use_client, capsys):  # noqa: F811
    use_client(FakeClient(drafts=ClientError("HTTP 401: bad key", status=401)))
    assert cli.main(["drafts", "list"]) == 3
    assert "HTTP 401" in capsys.readouterr().err


def test_show_prints_the_whole_draft(console, use_client):  # noqa: F811
    c = use_client(FakeClient(draft={**DRAFT, "job_id": "11111111-aaaa"}))
    assert cli.main(["drafts", "show", DID]) == 0
    assert c.calls == [("draft", (DID,), {})]
    out = _out(console)
    for text in (DID, "How bees make honey", "Honey, made", "story", "fake", "11111111-aaaa", "They fan it into honey"):
        assert text in out


def test_show_unknown_id_is_an_error(use_client, capsys):  # noqa: F811
    use_client(FakeClient(draft=ClientError("HTTP 404: draft not found", status=404)))
    assert cli.main(["drafts", "show", "nope"]) == 4
    assert "HTTP 404: draft not found" in capsys.readouterr().err


def test_edit_title_and_script_file(console, use_client, tmp_path):  # noqa: F811
    f = tmp_path / "s.txt"
    f.write_text("[a] New words, long enough to pass.", encoding="utf-8")
    c = use_client(FakeClient(update_draft=DRAFT))
    assert cli.main(["drafts", "edit", DID, "--title", "New title", "--script-file", str(f)]) == 0
    assert c.calls == [
        ("update_draft", (DID,), {"title": "New title", "script": "[a] New words, long enough to pass."})
    ]
    assert "updated draft" in _out(console).lower()


def test_edit_only_title_sends_only_title(console, use_client):  # noqa: F811
    c = use_client(FakeClient(update_draft=DRAFT))
    assert cli.main(["drafts", "edit", DID, "--title", "New title"]) == 0
    assert c.calls == [("update_draft", (DID,), {"title": "New title"})]
    assert "script" not in c.calls[0][2]


def test_edit_only_script_file_sends_only_script(console, use_client, tmp_path):  # noqa: F811
    f = tmp_path / "s.txt"
    f.write_text("[a] Only words, but enough of them here.", encoding="utf-8")
    c = use_client(FakeClient(update_draft=DRAFT))
    assert cli.main(["drafts", "edit", DID, "--script-file", str(f)]) == 0
    ((name, args, kwargs),) = c.calls
    assert (name, args) == ("update_draft", (DID,))
    assert kwargs == {"script": "[a] Only words, but enough of them here."} and "title" not in kwargs


def test_edit_with_nothing_to_change_exits(use_client):  # noqa: F811
    c = use_client(FakeClient())
    with pytest.raises(SystemExit, match="nothing to change"):
        cli.main(["drafts", "edit", DID])
    assert c.calls == []


def test_edit_conflict_is_exit_1(use_client, capsys):  # noqa: F811
    use_client(FakeClient(update_draft=ClientError("HTTP 409: this draft is already a video", status=409)))
    assert cli.main(["drafts", "edit", DID, "--title", "Abc"]) == 5
    assert "HTTP 409" in capsys.readouterr().err


def test_delete_with_yes_skips_the_question(console, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("must not ask"))
    c = use_client(FakeClient(delete_draft=None))
    assert cli.main(["drafts", "delete", DID, "--yes"]) == 0
    assert c.calls == [("delete_draft", (DID,), {})]
    out = _out(console).lower()
    assert f"deleted draft {DID[:8]}" in out and DID not in out


def test_delete_asks_and_confirms(console, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "delete")
    c = use_client(FakeClient(delete_draft=None))
    assert cli.main(["drafts", "delete", DID]) == 0
    assert len(asked) == 1 and "delete" in asked[0]
    assert c.calls == [("delete_draft", (DID,), {})]


def test_delete_declined_does_nothing(console, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: "no")
    c = use_client(FakeClient(delete_draft=None))
    assert cli.main(["drafts", "delete", DID]) == 1
    assert c.calls == []
    assert "not deleted" in _out(console)


def test_delete_client_error(use_client, capsys):  # noqa: F811
    use_client(FakeClient(delete_draft=ClientError("HTTP 404: draft not found", status=404)))
    assert cli.main(["drafts", "delete", DID, "--yes"]) == 4
    assert "HTTP 404" in capsys.readouterr().err


def test_render_without_flags_sends_no_options_and_prints_job(console, use_client):  # noqa: F811
    c = use_client(FakeClient(render_draft=_job("22222222-bbbb", status="queued", progress=0.0)))
    assert cli.main(["drafts", "render", DID]) == 0
    assert c.calls == [("render_draft", (DID,), {})]
    out = _out(console)
    assert "22222222-bbbb" in out and "watch" in out


def test_render_passes_make_flags_through(console, use_client):  # noqa: F811
    c = use_client(FakeClient(render_draft=_job("22222222-bbbb", status="queued", progress=0.0)))
    argv = [
        "drafts", "render", DID,
        "--template", "calm",
        "--transition", "glitch",
        "--no-effects",
        "--voice", "af_bella",
        "--speed", "1.1",
        "--visuals", "stock",
        "--caption-style", "pop",
        "--caption-font", "font-1",
        "--caption-emoji",
    ]  # fmt: skip
    assert cli.main(argv) == 0
    assert c.calls == [
        (
            "render_draft",
            (DID,),
            {
                "template": "calm",
                "transition": "glitch",
                "effects": False,
                "voice": "af_bella",
                "speed": 1.1,
                "visuals": "stock",
                "caption_style": "pop",
                "caption_font": "font-1",
                "caption_emoji": True,
            },
        )
    ]


def test_render_caption_emoji_needs_a_style(use_client):  # noqa: F811
    use_client(FakeClient(render_draft=_job()))
    with pytest.raises(SystemExit, match="--caption-emoji needs --caption-style"):
        cli.main(["drafts", "render", DID, "--caption-emoji"])


def test_render_watch_downloads_the_video(console, use_client, tmp_path, no_ffmpeg):  # noqa: F811
    c = use_client(FakeClient(render_draft=_job("22222222-bbbb", status="queued", progress=0.0), job=_job()))
    assert cli.main(["drafts", "render", DID, "--watch", "--out", str(tmp_path)]) == 0
    assert c.calls[0] == ("render_draft", (DID,), {})
    assert ("job", ("22222222-bbbb",), {}) in c.calls
    assert any(dest.name == "output.mp4" for _url, dest in c.downloads)
    assert "Honey" in _out(console)


def test_render_watch_failed_job_exits_1(console, use_client, tmp_path):  # noqa: F811
    c = use_client(
        FakeClient(
            render_draft=_job("22222222-bbbb", status="queued"),
            job=_job("22222222-bbbb", status="failed", error="no footage"),
        )
    )
    assert cli.main(["drafts", "render", DID, "--watch", "--out", str(tmp_path)]) == 1
    assert "no footage" in _out(console)
    assert c.downloads == []


def test_render_already_a_video_is_exit_1(use_client, capsys):  # noqa: F811
    use_client(FakeClient(render_draft=ClientError("HTTP 409: this draft is already a video (job x)", status=409)))
    assert cli.main(["drafts", "render", DID]) == 5
    assert "HTTP 409" in capsys.readouterr().err


def test_drafts_without_subcommand_exits_2(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["drafts"])
    assert exc.value.code == 2


def test_create_script_file_gets_the_same_early_markup_check(use_client, tmp_path):  # noqa: F811
    c = use_client(FakeClient())
    bad = tmp_path / "bad.txt"
    bad.write_text("Fine.\n\n[never closed. Oops.", encoding="utf-8")
    with pytest.raises(SystemExit, match=r"script file: scene 2: \[ is never closed"):
        cli.main(["drafts", "create", "T", "--script-file", str(bad)])
    assert c.calls == []
