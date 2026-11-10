"""`video-studio uploads list|add|delete` (CLI-07): your uploaded source and voiceover files."""

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

UP = {
    "id": "8f0c1d2e-0000-4000-8000-000000000001",
    "kind": "video",
    "filename": "talk.mp4",
    "status": "ready",
    "size_bytes": 5_000_000,
    "duration_ms": 61_000,
    "created_at": "2026-11-06T10:00:00",
}


def test_list_shows_uploads_and_passes_limit(use_client, console):  # noqa: F811
    c = use_client(FakeClient(uploads=[UP]))
    assert cli.main(["uploads", "list", "--limit", "5"]) == 0
    assert c.calls == [("uploads", (), {"limit": 5})]
    out = _out(console)
    assert "talk.mp4" in out and UP["id"] in out and "ready" in out


def test_list_default_limit_and_empty(use_client, console):  # noqa: F811
    c = use_client(FakeClient(uploads=[]))
    assert cli.main(["uploads", "list"]) == 0
    assert c.calls == [("uploads", (), {"limit": 20})]
    assert "no uploads" in _out(console)


def test_add_uploads_and_prints_id(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "talk.mp4"
    f.write_bytes(b"x" * 10)
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["uploads", "add", str(f)]) == 0
    assert c.calls[0][0] == "upload" and c.calls[0][1][0] == f
    assert UP["id"] in _out(console)


def test_add_rejected_upload_is_an_error(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    use_client(FakeClient(upload={**UP, "status": "rejected", "error": "not a video"}))
    assert cli.main(["uploads", "add", str(f)]) == 1
    assert "not a video" in _out(console)


def test_add_missing_file(use_client, console, tmp_path):  # noqa: F811
    c = use_client(FakeClient(upload=UP))
    assert cli.main(["uploads", "add", str(tmp_path / "nope.mp4")]) == 1
    assert "no such file" in _out(console)
    assert c.calls == []


def test_delete_asks_and_declines(use_client, console, monkeypatch):  # noqa: F811
    c = use_client(FakeClient(delete_upload=UP))
    monkeypatch.setattr("builtins.input", lambda _p: "no")
    assert cli.main(["uploads", "delete", UP["id"]]) == 1
    assert c.calls == []
    assert "not deleted" in _out(console)


def test_delete_confirmed_interactively(use_client, console, monkeypatch):  # noqa: F811
    c = use_client(FakeClient(delete_upload=UP))
    monkeypatch.setattr("builtins.input", lambda _p: "delete")
    assert cli.main(["uploads", "delete", UP["id"]]) == 0
    assert c.calls == [("delete_upload", (UP["id"],), {})]
    assert "deleted" in _out(console)


def test_delete_yes_skips_prompt(use_client, console, monkeypatch):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _p: pytest.fail("must not prompt"))
    c = use_client(FakeClient(delete_upload=UP))
    assert cli.main(["uploads", "delete", UP["id"], "--yes"]) == 0
    assert c.calls == [("delete_upload", (UP["id"],), {})]


def test_client_error_exits_1(use_client, console, capsys):  # noqa: F811
    use_client(FakeClient(delete_upload=ClientError("a job is using this upload", 409)))
    assert cli.main(["uploads", "delete", UP["id"], "--yes"]) == 1
    assert "a job is using this upload" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["0", "101", "-3", "abc"])
def test_list_limit_is_range_checked(use_client, console, capsys, bad):  # noqa: F811
    c = use_client(FakeClient(uploads=[UP]))
    with pytest.raises(SystemExit) as exc:
        cli.main(["uploads", "list", "--limit", bad])
    assert exc.value.code == 2
    assert "1 and 100" in capsys.readouterr().err
    assert c.calls == []


def test_add_client_error_exits_1_with_message(use_client, console, capsys, tmp_path):  # noqa: F811
    f = tmp_path / "bad.mp4"
    f.write_bytes(b"x")
    use_client(FakeClient(upload=ClientError("not a video", 422)))
    assert cli.main(["uploads", "add", str(f)]) == 1
    assert "not a video" in capsys.readouterr().err


def test_add_reports_progress_through_the_callback(use_client, console, tmp_path):  # noqa: F811
    f = tmp_path / "talk.mp4"
    f.write_bytes(b"x" * 10)
    c = use_client(FakeClient(upload=dict(UP)))
    assert cli.main(["uploads", "add", str(f)]) == 0
    assert callable(c.calls[0][1][1])  # the same progress callback `caption` passes
