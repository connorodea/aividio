"""`video-studio channels version | credential set | credential remove` (CLI-12) over /v1/channels."""

import json
import os
import sys

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli, cli_channels
from video_studio.client import ClientError

PID = "6f1c2a8e-0000-4000-8000-000000000001"
SECRET = "s3cr3t-client-secret-XYZ"
REFRESH = "1//refresh-token-ABC"
TOKEN = {
    "client_id": "cid.apps.googleusercontent.com",
    "client_secret": SECRET,
    "refresh_token": REFRESH,
    "token": "ya29.access-token-QQQ",
    "token_uri": "https://oauth2.googleapis.com/token",
    "scopes": ["https://www.googleapis.com/auth/youtube.upload"],
}
SENT = {k: TOKEN[k] for k in ("client_id", "client_secret", "refresh_token")}
CHANNEL = {
    "id": "server-id-not-shown",
    "slug": "daily",
    "version": 3,
    "credential": {"connected": True, "bound_at": "2026-11-06"},
}


def _token_file(tmp_path, mode=0o600, data=TOKEN):
    path = tmp_path / "token.json"
    path.write_text(json.dumps(data))
    os.chmod(path, mode)
    return path


def _no_secret(*texts):
    for text in texts:
        for secret in (SECRET, REFRESH, TOKEN["token"]):
            assert secret not in text


def test_version_prints_config(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(channel_version={"version": 2, "config": {"niche": "tides"}, "created_at": "t"}))
    assert cli.main(["channels", "version", PID, "2"]) == 0
    assert fake.calls == [("channel_version", (PID, 2), {})]
    out = _out(console)
    assert "tides" in out and '"version": 2' in out


def test_version_must_be_a_number(capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(channel_version={}))
    with pytest.raises(SystemExit):
        cli.main(["channels", "version", PID, "two"])
    assert fake.calls == []


def test_version_client_error_exits_1(capsys, console, use_client):  # noqa: F811
    use_client(FakeClient(channel_version=ClientError("HTTP 404: version not found")))
    assert cli.main(["channels", "version", PID, "9"]) == 1
    assert "version not found" in capsys.readouterr().err


def test_credential_set_from_file(tmp_path, capsys, console, use_client):  # noqa: F811
    path = _token_file(tmp_path)
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    argv = ["channels", "credential", "set", PID, "--file", str(path)]
    assert cli.main(argv) == 0
    assert fake.calls == [("put_channel_credential", (PID, SENT), {})]
    out, err = _out(console), capsys.readouterr()
    assert "connected" in out and PID in out
    assert "warning" not in err.err
    _no_secret(out, err.out, err.err, " ".join(argv))


def test_credential_set_warns_on_readable_file(tmp_path, capsys, console, use_client):  # noqa: F811
    path = _token_file(tmp_path, mode=0o644)
    use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 0
    err = capsys.readouterr().err
    assert "warning" in err and "chmod 600" in err
    _no_secret(err, _out(console))


def test_credential_set_refuses_missing_file(tmp_path, capsys, use_client):  # noqa: F811
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(tmp_path / "nope.json")]) == 1
    assert "not found" in capsys.readouterr().err
    assert fake.calls == []


def test_credential_set_refuses_bad_json_without_echoing_it(tmp_path, capsys, use_client):  # noqa: F811
    path = tmp_path / "token.json"
    path.write_text(f"{{client_secret: {SECRET}")
    os.chmod(path, 0o600)
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 1
    err = capsys.readouterr().err
    assert "JSON" in err
    _no_secret(err)
    assert fake.calls == []


def test_credential_set_refuses_missing_fields(tmp_path, capsys, use_client):  # noqa: F811
    path = _token_file(tmp_path, data={"client_id": "x", "client_secret": SECRET})
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 1
    err = capsys.readouterr().err
    assert "refresh_token" in err
    _no_secret(err)
    assert fake.calls == []


@pytest.mark.parametrize(("field", "limit"), [("client_id", 512), ("client_secret", 512), ("refresh_token", 2048)])
def test_credential_set_refuses_oversize_field(tmp_path, capsys, console, use_client, field, limit):  # noqa: F811
    big = "Z" * (limit + 1)
    path = _token_file(tmp_path, data={**TOKEN, field: big})
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 1
    err = capsys.readouterr()
    assert field in err.err and str(limit) in err.err
    _no_secret(err.out, err.err, _out(console))
    assert big not in err.out + err.err + _out(console)
    assert fake.calls == []


def test_credential_set_accepts_field_at_limit(tmp_path, use_client):  # noqa: F811
    path = _token_file(tmp_path, data={**TOKEN, "refresh_token": "R" * 2048})
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 0
    assert len(fake.calls) == 1


def test_length_limits_match_the_api():
    import video_studio.api  # noqa: F401  (channel_api is loaded by the app; importing it alone is circular)
    from video_studio.channel_api import CredentialIn

    for name, limit in cli_channels.MAX_LENGTHS.items():
        meta = CredentialIn.model_fields[name].metadata
        assert [m.max_length for m in meta if hasattr(m, "max_length")] == [limit]


def test_credential_set_from_youtube_login(tmp_path, capsys, console, use_client, monkeypatch):  # noqa: F811
    path = _token_file(tmp_path)
    monkeypatch.setattr(cli_channels, "youtube_login_token_path", lambda: path)
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--from-youtube-login"]) == 0
    assert fake.calls == [("put_channel_credential", (PID, SENT), {})]
    err = capsys.readouterr()
    _no_secret(_out(console), err.out, err.err)


def test_youtube_login_path_is_where_login_saves():
    assert cli.YT_TOKEN == "youtube_token.json"
    assert cli_channels.youtube_login_token_path() == cli.YT_DIR / cli.YT_TOKEN


def test_credential_set_not_logged_in(tmp_path, capsys, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cli_channels, "youtube_login_token_path", lambda: tmp_path / "missing.json")
    fake = use_client(FakeClient(put_channel_credential=CHANNEL))
    assert cli.main(["channels", "credential", "set", PID, "--from-youtube-login"]) == 1
    assert "youtube login" in capsys.readouterr().err
    assert fake.calls == []


def test_credential_set_needs_exactly_one_source(use_client):  # noqa: F811
    use_client(FakeClient(put_channel_credential=CHANNEL))
    with pytest.raises(SystemExit):
        cli.main(["channels", "credential", "set", PID])
    with pytest.raises(SystemExit):
        cli.main(["channels", "credential", "set", PID, "--file", "a", "--from-youtube-login"])


def test_credential_set_has_no_secret_flag():
    with pytest.raises(SystemExit):
        cli.main(["channels", "credential", "set", PID, "--token", SECRET])


def test_credential_set_client_error_exits_1(tmp_path, capsys, use_client):  # noqa: F811
    path = _token_file(tmp_path)
    use_client(FakeClient(put_channel_credential=ClientError("HTTP 422: credential is for another channel")))
    assert cli.main(["channels", "credential", "set", PID, "--file", str(path)]) == 1
    err = capsys.readouterr().err
    assert "another channel" in err
    _no_secret(err)


def test_credential_remove_with_yes(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(delete_channel_credential=None))
    assert cli.main(["channels", "credential", "remove", PID, "--yes"]) == 0
    assert fake.calls == [("delete_channel_credential", (PID,), {})]
    assert "disconnected" in _out(console)


def test_credential_remove_confirmed(console, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "delete")
    fake = use_client(FakeClient(delete_channel_credential=None))
    assert cli.main(["channels", "credential", "remove", PID]) == 0
    assert fake.calls == [("delete_channel_credential", (PID,), {})]


def test_credential_remove_not_confirmed(console, use_client, monkeypatch):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    fake = use_client(FakeClient(delete_channel_credential=None))
    assert cli.main(["channels", "credential", "remove", PID]) == 1
    assert fake.calls == []
    assert "not deleted" in _out(console)


def test_credential_remove_client_error_exits_1(capsys, console, use_client):  # noqa: F811
    use_client(FakeClient(delete_channel_credential=ClientError("HTTP 404: channel not found")))
    assert cli.main(["channels", "credential", "remove", PID, "--yes"]) == 1
    assert "channel not found" in capsys.readouterr().err


def test_channels_help_lists_new_verbs(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = capsys.readouterr().out
    assert "version" in out and "credential" in out


def test_existing_channel_verbs_still_work(console, use_client):  # noqa: F811
    use_client(FakeClient(channel=CHANNEL))
    assert cli.main(["channels", "show", PID]) == 0
    assert "server-id-not-shown" in _out(console)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_group_readable_only_counts(tmp_path):
    assert cli_channels.too_open(_token_file(tmp_path, mode=0o640))
    assert cli_channels.too_open(_token_file(tmp_path, mode=0o604))
    assert not cli_channels.too_open(_token_file(tmp_path, mode=0o600))
    assert not cli_channels.too_open(_token_file(tmp_path, mode=0o400))
