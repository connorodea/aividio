"""`video-studio assets list | upload | delete` (CLI-06): the tenant's B-roll library over /v1/assets."""

import json

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

CLIP = {
    "name": "ocean-waves.mp4",
    "size_bytes": 2_048_000,
    "tags": ["ocean", "waves"],
    "license": "CC0",
    "author": "Ana",
}
BARE = {"name": "plain.mov", "size_bytes": 10, "tags": [], "license": None, "author": None}


def test_list_prints_table(console, use_client):  # noqa: F811
    use_client(FakeClient(assets=[CLIP, BARE]))
    assert cli.main(["assets", "list"]) == 0
    out = _out(console)
    for text in ("ocean-waves.mp4", "2048000", "ocean, waves", "CC0", "Ana", "plain.mov"):
        assert text in out


def test_list_empty(console, use_client):  # noqa: F811
    use_client(FakeClient(assets=[]))
    assert cli.main(["assets", "list"]) == 0
    assert "no assets" in _out(console).lower()


def test_list_json_prints_raw(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(assets=[CLIP]))
    assert cli.main(["assets", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [CLIP]


def test_upload_passes_args_through(tmp_path, console, use_client):  # noqa: F811
    clip = tmp_path / "Sea.MP4"
    clip.write_bytes(b"x")
    fake = use_client(FakeClient(upload_asset={**CLIP, "name": "sea.mp4"}))
    argv = ["assets", "upload", str(clip), "--tags", "a,b", "--license", "CC0", "--author", "Ana"]
    assert cli.main(argv) == 0
    assert fake.calls == [("upload_asset", (clip,), {"tags": "a,b", "license": "CC0", "author": "Ana"})]
    assert "sea.mp4" in _out(console)


def test_upload_defaults(tmp_path, console, use_client):  # noqa: F811
    clip = tmp_path / "a.webm"
    clip.write_bytes(b"x")
    fake = use_client(FakeClient(upload_asset=CLIP))
    assert cli.main(["assets", "upload", str(clip)]) == 0
    assert fake.calls == [("upload_asset", (clip,), {"tags": "", "license": "", "author": ""})]


def test_upload_bad_extension_makes_no_client_call(tmp_path, capsys, use_client):  # noqa: F811
    doc = tmp_path / "notes.txt"
    doc.write_text("x")
    fake = use_client(FakeClient(upload_asset=CLIP))
    assert cli.main(["assets", "upload", str(doc)]) == 1
    assert fake.calls == []
    err = capsys.readouterr().err
    assert ".mp4" in err and ".mkv" in err


def test_upload_missing_file(tmp_path, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(upload_asset=CLIP))
    assert cli.main(["assets", "upload", str(tmp_path / "gone.mp4")]) == 1
    assert fake.calls == []
    assert "not found" in capsys.readouterr().err


def test_delete_with_yes(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(delete_asset={"deleted": "ocean-waves.mp4"}))
    assert cli.main(["assets", "delete", "ocean-waves.mp4", "--yes"]) == 0
    assert fake.calls == [("delete_asset", ("ocean-waves.mp4",), {})]
    assert "ocean-waves.mp4" in _out(console)


def test_delete_confirmed_by_prompt(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _p: "delete")
    fake = use_client(FakeClient(delete_asset={"deleted": "x.mp4"}))
    assert cli.main(["assets", "delete", "x.mp4"]) == 0
    assert [c[0] for c in fake.calls] == ["delete_asset"]


def test_delete_declined_makes_no_call(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _p: "no")
    fake = use_client(FakeClient(delete_asset={"deleted": "x.mp4"}))
    assert cli.main(["assets", "delete", "x.mp4"]) == 1
    assert fake.calls == []
    assert "not deleted" in _out(console)


def test_client_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(assets=ClientError("API error 500")))
    assert cli.main(["assets", "list"]) == 1
    assert "API error 500" in capsys.readouterr().err


def test_delete_client_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(delete_asset=ClientError("asset not found")))
    assert cli.main(["assets", "delete", "nope.mp4", "--yes"]) == 1
    assert "asset not found" in capsys.readouterr().err


def test_upload_expands_a_tilde_path(tmp_path, monkeypatch, console, use_client):  # noqa: F811
    (tmp_path / "Sea.mp4").write_bytes(b"x")
    monkeypatch.setenv("HOME", str(tmp_path))
    fake = use_client(FakeClient(upload_asset=CLIP))
    assert cli.main(["assets", "upload", "~/Sea.mp4"]) == 0
    assert fake.calls[0][1][0] == tmp_path / "Sea.mp4"


def test_suffixes_match_server():
    from video_studio import asset_library, cli_assets

    assert set(cli_assets._SUFFIXES) == set(asset_library.VIDEO_SUFFIXES)


def test_upload_error_lists_suffixes_sorted(tmp_path, capsys, use_client):  # noqa: F811
    doc = tmp_path / "notes.txt"
    doc.write_text("x")
    use_client(FakeClient(upload_asset=CLIP))
    assert cli.main(["assets", "upload", str(doc)]) == 1
    assert ".mkv, .mov, .mp4, .webm" in capsys.readouterr().err
