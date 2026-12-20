"""`video-studio webhooks secret create | show` and `webhooks status JOB_ID` (CLI-10): the webhook routes."""

import json

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

SECRET = "whsec_abc123supersecret"
NONE = {"configured": False, "created_at": None}
HAVE = {"configured": True, "created_at": "2026-11-01T10:00:00"}
CREATED = {"secret": SECRET, "created_at": "2026-11-06T12:00:00"}
DELIVERY = {
    "id": "d1",
    "job_id": "j1",
    "url": "https://example.com/hook",
    "status": "failed",
    "attempts": 3,
    "next_attempt_at": None,
    "last_status_code": 500,
    "last_error": "http_500",
    "delivered_at": None,
}


def test_create_first_secret_prints_it_once_without_asking(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _p: (_ for _ in ()).throw(AssertionError("asked")))
    fake = use_client(FakeClient(webhook_secret=NONE, create_webhook_secret=CREATED))
    assert cli.main(["webhooks", "secret", "create"]) == 0
    assert [c[0] for c in fake.calls] == ["webhook_secret", "create_webhook_secret"]
    out = _out(console)
    assert SECRET in out and "not shown again" in out


def test_rotate_declined_makes_no_create_call(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _p: "n")
    fake = use_client(FakeClient(webhook_secret=HAVE, create_webhook_secret=CREATED))
    assert cli.main(["webhooks", "secret", "create"]) == 1
    assert [c[0] for c in fake.calls] == ["webhook_secret"]
    out = _out(console)
    assert SECRET not in out and "not rotated" in out


def test_rotate_empty_answer_declines(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _p: "")
    fake = use_client(FakeClient(webhook_secret=HAVE, create_webhook_secret=CREATED))
    assert cli.main(["webhooks", "secret", "create"]) == 1
    assert [c[0] for c in fake.calls] == ["webhook_secret"]


def test_rotate_accepted_prints_new_secret(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("video_studio.cli_output.stdin_is_tty", lambda: True)
    prompts = []
    monkeypatch.setattr("builtins.input", lambda p: prompts.append(p) or "y")
    fake = use_client(FakeClient(webhook_secret=HAVE, create_webhook_secret=CREATED))
    assert cli.main(["webhooks", "secret", "create"]) == 0
    assert [c[0] for c in fake.calls] == ["webhook_secret", "create_webhook_secret"]
    assert "receivers" in prompts[0] and "2026-11-01" in prompts[0]
    assert SECRET in _out(console)


def test_rotate_yes_skips_prompt_and_state_check(monkeypatch, console, use_client):  # noqa: F811
    monkeypatch.setattr("builtins.input", lambda _p: (_ for _ in ()).throw(AssertionError("asked")))
    fake = use_client(FakeClient(webhook_secret=HAVE, create_webhook_secret=CREATED))
    assert cli.main(["webhooks", "secret", "create", "--yes"]) == 0
    assert [c[0] for c in fake.calls] == ["create_webhook_secret"]
    assert SECRET in _out(console)


def test_show_configured_never_prints_a_secret(console, use_client):  # noqa: F811
    use_client(FakeClient(webhook_secret={**HAVE, "secret": SECRET}))
    assert cli.main(["webhooks", "secret", "show"]) == 0
    out = _out(console)
    assert "2026-11-01" in out and SECRET not in out


def test_show_not_configured(console, use_client):  # noqa: F811
    use_client(FakeClient(webhook_secret=NONE))
    assert cli.main(["webhooks", "secret", "show"]) == 0
    assert "no webhook secret" in _out(console).lower()


def test_status_prints_table(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(job_webhook=DELIVERY))
    assert cli.main(["webhooks", "status", "j1"]) == 0
    assert fake.calls == [("job_webhook", ("j1",), {})]
    out = _out(console)
    for text in ("failed", "3", "500", "http_500", "https://example.com/hook"):
        assert text in out


def test_status_json_prints_raw(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(job_webhook=DELIVERY))
    assert cli.main(["webhooks", "status", "j1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == DELIVERY


def test_status_client_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(job_webhook=ClientError("this job has no webhook")))
    assert cli.main(["webhooks", "status", "j1"]) == 1
    assert "no webhook" in capsys.readouterr().err


def test_create_client_error_exits_1(capsys, use_client):  # noqa: F811
    use_client(FakeClient(webhook_secret=NONE, create_webhook_secret=ClientError("webhook secrets are not available")))
    assert cli.main(["webhooks", "secret", "create"]) == 1
    assert "not available" in capsys.readouterr().err
