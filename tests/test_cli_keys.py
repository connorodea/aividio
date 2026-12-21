"""`video-studio keys list | create | revoke | rotate` (PR-02), driven through cli.main() with a fake client."""

# ruff: noqa: F811  (the console and use_client fixtures are imported from test_cli_more, then requested by name)

import json

import httpx
import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientConfig, ClientError

OLD = {
    "id": "aaaaaaaa-0000-0000-0000-000000000001",
    "created_at": "2026-11-01T00:00:00+00:00",
    "revoked_at": None,
    "active": True,
    "current": True,
}
SPARE = {
    "id": "bbbbbbbb-0000-0000-0000-000000000002",
    "created_at": "2026-11-02T00:00:00+00:00",
    "revoked_at": "2026-11-03T00:00:00+00:00",
    "active": False,
    "current": False,
}
NEW = {
    "id": "cccccccc-0000-0000-0000-000000000003",
    "created_at": "2026-11-06T00:00:00+00:00",
    "revoked_at": None,
    "active": True,
    "current": False,
    "api_key": "vs_brand_new_secret",
}


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    path = tmp_path / "cfg.json"
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", path)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    return path


def test_keys_list_shows_status_and_the_key_in_use(use_client, console):
    c = use_client(FakeClient(keys=[OLD, SPARE]))
    assert cli.main(["keys", "list"]) == 0
    out = _out(console)
    assert c.calls == [("keys", (), {})]
    assert OLD["id"] in out and SPARE["id"] in out
    assert "in use" in out and "revoked" in out


def test_keys_create_prints_the_raw_key_once(use_client, console):
    c = use_client(FakeClient(create_key=NEW))
    assert cli.main(["keys", "create"]) == 0
    out = _out(console)
    assert c.calls == [("create_key", (), {})]
    assert "vs_brand_new_secret" in out and "shown once" in out


def test_keys_revoke_needs_typed_confirmation(use_client, console, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = use_client(FakeClient(revoke_key=SPARE))
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    assert cli.main(["keys", "revoke", SPARE["id"]]) == 1
    assert c.calls == [] and "not revoked" in _out(console)


def test_keys_revoke_confirmed_interactively(use_client, console, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    prompts = []
    c = use_client(FakeClient(revoke_key=SPARE))
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or " REVOKE ")
    assert cli.main(["keys", "revoke", SPARE["id"]]) == 0
    assert SPARE["id"] in prompts[0]
    assert c.calls == [("revoke_key", (SPARE["id"],), {"confirm_self": False})]
    assert "revoked" in _out(console)


def test_keys_revoke_yes_and_confirm_self(use_client, console, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("--yes must not prompt"))
    c = use_client(FakeClient(revoke_key={**OLD, "active": False, "revoked_at": "now"}))
    assert cli.main(["keys", "revoke", OLD["id"], "--yes", "--confirm-self"]) == 0
    assert c.calls == [("revoke_key", (OLD["id"],), {"confirm_self": True})]


def test_keys_revoke_server_refusal_exits_one(use_client, console, capsys):
    use_client(FakeClient(revoke_key=ClientError("HTTP 409: cannot revoke the tenant's last active key")))
    assert cli.main(["keys", "revoke", OLD["id"], "--yes"]) == 1
    assert "last active key" in capsys.readouterr().err


def test_keys_rotate_creates_saves_then_revokes_old_with_the_new_key(use_client, console, config_path, monkeypatch):
    old = use_client(FakeClient(keys=[OLD, SPARE], create_key=NEW))
    fresh = FakeClient(keys=[{**OLD, "current": False}, {**NEW, "current": True}], revoke_key={**OLD, "active": False})
    made = []
    monkeypatch.setattr(cli, "_client_for", lambda url, key: made.append((url, key)) or fresh)
    assert cli.main(["keys", "rotate", "--yes"]) == 0
    assert [name for name, *_ in old.calls] == ["keys", "create_key"]
    assert made == [("http://api", "vs_brand_new_secret")]
    assert [c[:2] for c in fresh.calls] == [("keys", ()), ("revoke_key", (OLD["id"],))]
    assert json.loads(config_path.read_text()) == {"url": "http://api", "api_key": "vs_brand_new_secret"}
    out = _out(console)
    assert OLD["id"] in out and NEW["id"] in out
    assert "vs_brand_new_secret" not in out  # saved to the config, not printed


def test_keys_rotate_keeps_the_new_key_saved_when_revoke_fails(use_client, console, config_path, monkeypatch):
    use_client(FakeClient(keys=[OLD], create_key=NEW))
    fresh = FakeClient(keys=[{**NEW, "current": True}], revoke_key=ClientError("HTTP 503: down"))
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert json.loads(config_path.read_text())["api_key"] == "vs_brand_new_secret"
    assert "still active" in _out(console)


def test_keys_rotate_needs_typed_confirmation(use_client, console, config_path, monkeypatch):
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    c = use_client(FakeClient(keys=[OLD], create_key=NEW))
    monkeypatch.setattr("builtins.input", lambda prompt: "nope")
    assert cli.main(["keys", "rotate"]) == 1
    assert [name for name, *_ in c.calls] == ["keys"] and not config_path.exists()


def test_keys_rotate_refuses_when_vs_api_key_overrides_the_config(use_client, console, config_path, monkeypatch):
    c = use_client(FakeClient(keys=[OLD], create_key=NEW, revoke_key={**OLD, "active": False}))
    monkeypatch.setenv("VS_API_KEY", "vs_old")
    monkeypatch.setattr(cli, "_client_for", lambda url, key: pytest.fail("must not build a client for a new key"))
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert c.calls == [] and not config_path.exists()
    out = _out(console)
    assert "VS_API_KEY" in out and "keys create" in out and "keys revoke" in out


def test_keys_rotate_falls_back_to_server_rotate_at_active_key_cap(use_client, console, config_path, monkeypatch):
    old = use_client(
        FakeClient(
            keys=[OLD],
            create_key=ClientError("HTTP 409: 20 active keys already", status=409),
            rotate_key=NEW,
        )
    )
    fresh = FakeClient(keys=[{**OLD, "active": False, "current": False}, {**NEW, "current": True}])
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    assert cli.main(["keys", "rotate", "--yes"]) == 0
    assert [c[:2] for c in old.calls] == [("keys", ()), ("create_key", ()), ("rotate_key", (OLD["id"],))]
    assert [c[:2] for c in fresh.calls] == [("keys", ())]
    assert json.loads(config_path.read_text()) == {"url": "http://api", "api_key": "vs_brand_new_secret"}
    out = _out(console)
    assert OLD["id"] in out and NEW["id"] in out and "vs_brand_new_secret" not in out


def test_keys_rotate_handles_transport_error_when_revoking_old_key(use_client, console, config_path, monkeypatch):
    use_client(FakeClient(keys=[OLD], create_key=NEW))
    fresh = FakeClient(keys=[{**NEW, "current": True}], revoke_key=httpx.ConnectError("network down"))
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert json.loads(config_path.read_text())["api_key"] == "vs_brand_new_secret"
    assert "still active" in _out(console)


def test_keys_rotate_revokes_new_key_when_saving_config_fails(use_client, console, config_path, monkeypatch):
    old = use_client(FakeClient(keys=[OLD], create_key=NEW, revoke_key={**NEW, "active": False}))
    fresh = FakeClient(keys=[{**NEW, "current": True}])
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    monkeypatch.setattr(ClientConfig, "save", lambda self: (_ for _ in ()).throw(OSError("read-only filesystem")))
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert [c[:2] for c in old.calls] == [("keys", ()), ("create_key", ()), ("revoke_key", (NEW["id"],))]
    assert not config_path.exists()


def test_keys_rotate_at_cap_prints_new_key_once_when_saving_config_fails(
    use_client, console, config_path, capsys, monkeypatch
):
    old = use_client(
        FakeClient(
            keys=[OLD],
            create_key=ClientError("HTTP 409: 20 active keys already", status=409),
            rotate_key=NEW,
        )
    )
    fresh = FakeClient(keys=[{**NEW, "current": True}])
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    monkeypatch.setattr(ClientConfig, "save", lambda self: (_ for _ in ()).throw(OSError("read-only filesystem")))
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert [c[:2] for c in old.calls] == [("keys", ()), ("create_key", ()), ("rotate_key", (OLD["id"],))]
    assert fresh.calls == []
    assert not config_path.exists()
    err = capsys.readouterr().err
    assert err.count("vs_brand_new_secret") == 1
    assert OLD["id"] in err and NEW["id"] in err and "shown once" in err
    assert "vs_brand_new_secret" not in _out(console)


@pytest.mark.parametrize(
    "verify_err",
    [ClientError("HTTP 503: down", status=503), httpx.ConnectError("network down")],
)
def test_keys_rotate_at_cap_keeps_saved_key_and_reports_state_when_verify_fails(
    use_client, console, config_path, capsys, monkeypatch, verify_err
):
    old = use_client(
        FakeClient(
            keys=[OLD],
            create_key=ClientError("HTTP 409: 20 active keys already", status=409),
            rotate_key=NEW,
        )
    )
    fresh = FakeClient(keys=verify_err)
    monkeypatch.setattr(cli, "_client_for", lambda url, key: fresh)
    assert cli.main(["keys", "rotate", "--yes"]) == 1
    assert [c[:2] for c in old.calls] == [("keys", ()), ("create_key", ()), ("rotate_key", (OLD["id"],))]
    assert [c[:2] for c in fresh.calls] == [("keys", ())]
    assert json.loads(config_path.read_text()) == {"url": "http://api", "api_key": "vs_brand_new_secret"}
    out = _out(console)
    assert NEW["id"] in out and str(config_path) in out and OLD["id"] in out and "revoked" in out
    assert "vs_brand_new_secret" not in out and "vs_brand_new_secret" not in capsys.readouterr().err
