"""`video-studio commissioning decide | approve | reject | revise | submit | brief | dispatch | receipt | run` through a
mocked HTTP client: each prints exactly one JSON document, never prompts, and exits 1 on an API error."""

import json

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

CID = "c-1"
HASH = "a" * 64
DECISION = {"decision": "approve", "revision": 2, "content_hash": HASH, "notes": ""}
RESULT = {"commission_id": CID, "status": "approved", "decision": {"decision": "approve", "revision": 2}}


@pytest.fixture
def no_prompt(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("commissioning must never prompt")

    monkeypatch.setattr("builtins.input", refuse)


def _one_json_document(recorded) -> object:
    return json.loads(_out(recorded))


@pytest.mark.parametrize("verb", ["approve", "reject"])
def test_approve_and_reject_send_the_bound_decision(verb, use_client, console, no_prompt):  # noqa: F811
    client = use_client(FakeClient(commission_decide=RESULT))
    assert cli.main(["commissioning", verb, CID, "--revision", "2", "--hash", HASH]) == 0
    name, args, _ = client.calls[-1]
    assert name == "commission_decide" and args[0] == CID
    assert args[1]["decision"] == ("approve" if verb == "approve" else "reject")
    assert args[1]["revision"] == 2 and args[1]["content_hash"] == HASH
    assert _one_json_document(console) == RESULT


def test_decide_defer_is_accepted_and_notes_are_kept(use_client, console, no_prompt):  # noqa: F811
    client = use_client(FakeClient(commission_decide=RESULT))
    rc = cli.main(["commissioning", "decide", "defer", CID, "--revision", "2", "--hash", HASH, "--notes", "later"])
    assert rc == 0
    body = client.calls[-1][1][1]
    assert body == {"decision": "defer", "revision": 2, "content_hash": HASH, "notes": "later"}
    assert _one_json_document(console) == RESULT


def test_decide_rejects_an_unknown_decision_before_any_request(use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(commission_decide=RESULT))
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "decide", "maybe", CID, "--revision", "2", "--hash", HASH])
    assert exc.value.code == 2
    assert client.calls == []


@pytest.mark.parametrize("missing", [["--revision", "2"], ["--hash", HASH]])
def test_decision_requires_revision_and_hash(missing, use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(commission_decide=RESULT))
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "approve", CID, *missing])
    assert exc.value.code == 2
    assert client.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["approve", CID, "--revision", "2", "--hash", HASH],
        ["reject", CID, "--revision", "2", "--hash", HASH],
        ["decide", "defer", CID, "--revision", "2", "--hash", HASH],
    ],
)
def test_decision_api_error_exits_1_with_message(argv, use_client, console, capsys, no_prompt):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(commission_decide=ClientError("stale revision", status=409)))
    assert cli.main(["commissioning", *argv]) == cli_output.EXIT_CONFLICT
    captured = capsys.readouterr()
    assert "error: stale revision" in captured.err
    assert captured.out == ""


def test_show_api_error_exits_1_and_prints_no_json(use_client, console, capsys):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(commission=ClientError("not found", status=404)))
    assert cli.main(["commissioning", "show", CID]) == cli_output.EXIT_NOT_FOUND
    assert "error: not found" in capsys.readouterr().err
    assert _out(console) == ""


def test_show_prints_one_json_document(use_client, console, no_prompt):  # noqa: F811
    body = {"commission_id": CID, "current_revision": 2}
    use_client(FakeClient(commission=body))
    assert cli.main(["commissioning", "show", CID]) == 0
    assert _one_json_document(console) == body


def test_brief_api_error_exits_1(use_client, console, capsys):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(commission_brief=ClientError("not approved yet", status=409)))
    assert cli.main(["commissioning", "brief", CID]) == cli_output.EXIT_CONFLICT
    assert "error: not approved yet" in capsys.readouterr().err


def test_dispatch_passes_the_idempotency_key(use_client, console, no_prompt):  # noqa: F811
    receipt = {"receipt_id": "r-1", "replayed": False, "dry_run": True}
    client = use_client(FakeClient(commission_dispatch=receipt))
    argv = ["commissioning", "dispatch", CID, "--brief-hash", "b" * 64, "--idempotency-key", "k-1"]
    rc = cli.main([*argv, "--producer", "dry_run"])
    assert rc == 0
    name, args, _ = client.calls[-1]
    assert name == "commission_dispatch"
    assert args == (CID, {"producer": "dry_run", "brief_hash": "b" * 64}, "k-1")
    assert _one_json_document(console) == receipt


def test_dispatch_requires_an_idempotency_key(use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(commission_dispatch={}))
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "dispatch", CID, "--brief-hash", "b" * 64])
    assert exc.value.code == 2
    assert client.calls == []


def test_dispatch_rejects_a_producer_other_than_dry_run(use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(commission_dispatch={}))
    with pytest.raises(SystemExit) as exc:
        cli.main(
            ["commissioning", "dispatch", CID, "--brief-hash", "b" * 64, "--idempotency-key", "k", "--producer", "live"]
        )
    assert exc.value.code == 2
    assert client.calls == []


def test_receipt_api_error_exits_1(use_client, console, capsys):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(commission_receipt=ClientError("no such receipt", status=404)))
    assert cli.main(["commissioning", "receipt", "r-x"]) == cli_output.EXIT_NOT_FOUND
    assert "error: no such receipt" in capsys.readouterr().err


def test_run_rejects_count_out_of_range(use_client, console, capsys):  # noqa: F811
    client = use_client(FakeClient(commission_run={}))
    with pytest.raises(SystemExit) as exc:
        cli.main(["commissioning", "run", "--channel", "p-1", "--count", "6"])
    assert exc.value.code == 2
    assert client.calls == []


def test_run_sends_the_fixture_and_count(use_client, console, no_prompt):  # noqa: F811
    result = {"run_id": "run-1", "commissions": []}
    client = use_client(FakeClient(commission_run=result))
    rc = cli.main(["commissioning", "run", "--channel", "p-1", "--fixture", "synthetic-insufficient", "--count", "3"])
    assert rc == 0
    assert client.calls[-1][1][0] == {
        "channel_profile_id": "p-1",
        "fixture_id": "synthetic-insufficient",
        "requested_count": 3,
    }
    assert _one_json_document(console) == result


def test_run_api_error_exits_1(use_client, console, capsys):  # noqa: F811
    from video_studio import cli_output

    use_client(FakeClient(commission_run=ClientError("unknown channel", status=404)))
    assert cli.main(["commissioning", "run", "--channel", "nope"]) == cli_output.EXIT_NOT_FOUND
    assert "error: unknown channel" in capsys.readouterr().err
