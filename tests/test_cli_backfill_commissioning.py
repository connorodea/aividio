"""Backfill for `commissioning decide | reject` (cli_commissioning.py), driven through cli.main() with the real Client
over an httpx mock transport. run/list/show/revise/approve/brief/submit/dispatch/receipt are covered by
test_commissioning.py; this file covers the two decision commands it never invoked from the CLI."""

import json

import httpx
import pytest

from tests.test_cli_more import _out, console  # noqa: F401  (pytest fixture)
from video_studio import cli, cli_output
from video_studio.client import Client, ClientConfig

COMMISSION = "c0ffee00-0000-0000-0000-000000000001"
HASH = "ab" * 32
DECISION_PATH = f"/v1/commissioning/commissions/{COMMISSION}/decisions"


@pytest.fixture
def api(monkeypatch):
    """Every cli._client() call returns a real Client whose requests are recorded and answered from `state`."""
    state = {"requests": [], "status": 201, "body": {"commission_id": COMMISSION, "status": "recorded"}}

    def reply(request):
        state["requests"].append(request)
        return httpx.Response(state["status"], json=state["body"])

    config = ClientConfig("https://studio.example", "test-key")
    http = httpx.Client(
        base_url=config.url,
        headers={"Authorization": f"Bearer {config.api_key}"},
        transport=httpx.MockTransport(reply),
    )
    monkeypatch.setattr(cli, "_client", lambda: Client(config, http=http))
    return state


@pytest.mark.parametrize("decision", ["approve", "reject", "defer"])
def test_decide_posts_the_decision_for_the_reviewed_revision(api, console, decision):  # noqa: F811
    argv = [
        "commissioning",
        "decide",
        decision,
        COMMISSION,
        "--revision",
        "2",
        "--hash",
        HASH,
        "--notes",
        "checked the hook",
    ]
    assert cli.main(argv) == 0
    (request,) = api["requests"]
    assert (request.method, request.url.path) == ("POST", DECISION_PATH)
    assert request.headers["authorization"] == "Bearer test-key"
    assert json.loads(request.content) == {
        "decision": decision,
        "revision": 2,
        "content_hash": HASH,
        "notes": "checked the hook",
    }
    assert json.loads(_out(console)) == api["body"]


def test_decide_notes_default_to_empty(api, console):  # noqa: F811
    assert cli.main(["commissioning", "decide", "defer", COMMISSION, "--revision", "1", "--hash", HASH]) == 0
    assert json.loads(api["requests"][0].content)["notes"] == ""


def test_reject_is_decide_with_reject(api, console):  # noqa: F811
    argv = ["commissioning", "reject", COMMISSION, "--revision", "1", "--hash", HASH, "--notes", "off brand"]
    assert cli.main(argv) == 0
    (request,) = api["requests"]
    assert (request.method, request.url.path) == ("POST", DECISION_PATH)
    assert json.loads(request.content) == {
        "decision": "reject",
        "revision": 1,
        "content_hash": HASH,
        "notes": "off brand",
    }


def test_decide_refuses_an_unknown_decision_without_calling_the_server(api, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "decide", "publish", COMMISSION, "--revision", "1", "--hash", HASH])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
    assert api["requests"] == []


def test_reject_needs_the_revision_and_its_hash(api, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "reject", COMMISSION, "--revision", "1"])
    assert exc.value.code == 2
    assert "--hash" in capsys.readouterr().err
    assert api["requests"] == []


def test_a_stale_hash_is_refused_with_conflict_exit_and_an_error_line(api, capsys):
    api["status"] = 409
    api["body"] = {"detail": {"code": "stale_revision", "message": "revision 1 changed; show it again"}}
    assert (
        cli.main(["commissioning", "reject", COMMISSION, "--revision", "1", "--hash", HASH]) == cli_output.EXIT_CONFLICT
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert any(
        line.startswith("✗ error: HTTP 409: revision 1 changed; show it again") for line in captured.err.splitlines()
    )
