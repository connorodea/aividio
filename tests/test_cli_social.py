"""`video-studio social accounts ...` and `social post ...` (VS-07-010) over the HTTP client, with a fake client."""

import io
import json
import os
import sys

import pytest

from tests.test_cli_more import FakeClient, _out, console, use_client  # noqa: F401  (pytest fixtures)
from video_studio import cli
from video_studio.client import ClientError

PID = "6f1c2a8e-0000-4000-8000-000000000001"
POST = "33333333-3333-4333-8333-333333333333"
TOKEN = "tt-cli-access-token-XYZ"
ACCOUNT = {
    "channel_id": PID,
    "platform": "tiktok",
    "account_name": "creator",
    "account_id": None,
    "connected": True,
    "created_at": "2026-11-06T10:00:00",
    "updated_at": "2026-11-06T10:00:00",
}
POST_OBJ = {
    "id": POST,
    "platform": "tiktok",
    "state": "awaiting_review",
    "metadata_version": 2,
    "artifact_sha256": "a" * 64,
    "metadata": {"title": "Tides", "privacy": "private"},
    "publish_at": None,
    "publish_at_local": None,
    "external_video_id": None,
    "post_url": None,
    "last_error": None,
}


def _token_file(tmp_path, text=TOKEN + "\n", mode=0o600):
    path = tmp_path / "token.txt"
    path.write_text(text)
    os.chmod(path, mode)
    return path


def _no_token_in(*texts):
    for text in texts:
        assert TOKEN not in text


def test_connect_reads_the_token_file_and_never_prints_it(console, use_client, tmp_path, capsys):  # noqa: F811
    fake = use_client(FakeClient(put_social_account=ACCOUNT))
    path = _token_file(tmp_path)
    rc = cli.main(
        ["social", "accounts", "connect", "--channel", PID, "--platform", "tiktok", "--name", "creator",
         "--token-file", str(path)]
    )  # fmt: skip
    assert rc == 0
    name, args, _ = fake.calls[0]
    assert name == "put_social_account" and args[0] == PID and args[1] == "tiktok"
    assert args[2] == {"account_name": "creator", "account_id": None, "access_token": TOKEN}
    captured = capsys.readouterr()
    _no_token_in(_out(console), captured.out, captured.err)
    assert TOKEN not in " ".join(sys.argv)


def test_connect_reads_the_token_from_stdin(console, use_client, monkeypatch):  # noqa: F811
    fake = use_client(FakeClient(put_social_account=ACCOUNT))
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    rc = cli.main(
        [
            "social",
            "accounts",
            "connect",
            "--channel",
            PID,
            "--platform",
            "tiktok",
            "--name",
            "creator",
            "--token-stdin",
        ]
    )
    assert rc == 0 and fake.calls[0][1][2]["access_token"] == TOKEN


def test_connect_instagram_sends_the_numeric_account_id(console, use_client, tmp_path):  # noqa: F811
    fake = use_client(FakeClient(put_social_account={**ACCOUNT, "platform": "instagram", "account_id": "1784"}))
    rc = cli.main(
        ["social", "accounts", "connect", "--channel", PID, "--platform", "instagram", "--name", "reelcreator",
         "--account-id", "1784", "--token-file", str(_token_file(tmp_path))]
    )  # fmt: skip
    assert rc == 0 and fake.calls[0][1][2]["account_id"] == "1784"


def test_a_missing_token_file_stops_before_any_request(console, use_client, tmp_path, capsys):  # noqa: F811
    fake = use_client(FakeClient(put_social_account=ACCOUNT))
    rc = cli.main(
        ["social", "accounts", "connect", "--channel", PID, "--platform", "tiktok", "--name", "creator",
         "--token-file", str(tmp_path / "nope.txt")]
    )  # fmt: skip
    assert rc != 0 and fake.calls == []
    assert "token file not found" in capsys.readouterr().err


def test_an_empty_token_file_stops_before_any_request(console, use_client, tmp_path, capsys):  # noqa: F811
    fake = use_client(FakeClient(put_social_account=ACCOUNT))
    rc = cli.main(
        ["social", "accounts", "connect", "--channel", PID, "--platform", "tiktok", "--name", "creator",
         "--token-file", str(_token_file(tmp_path, text="  \n"))]
    )  # fmt: skip
    assert rc != 0 and fake.calls == [] and "empty" in capsys.readouterr().err


def test_connect_needs_exactly_one_token_source(console, use_client, tmp_path):  # noqa: F811
    use_client(FakeClient(put_social_account=ACCOUNT))
    with pytest.raises(SystemExit) as exc:
        cli.main(["social", "accounts", "connect", "--channel", PID, "--platform", "tiktok", "--name", "creator"])
    assert exc.value.code == 2


def test_connect_refuses_an_unknown_platform(console, use_client, tmp_path):  # noqa: F811
    fake = use_client(FakeClient(put_social_account=ACCOUNT))
    with pytest.raises(SystemExit) as exc:
        cli.main(["social", "accounts", "connect", "--channel", PID, "--platform", "myspace", "--name", "x",
                  "--token-file", str(_token_file(tmp_path))])  # fmt: skip
    assert exc.value.code == 2 and fake.calls == []


def test_accounts_list_renders_a_table_and_json(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(social_accounts=[ACCOUNT]))
    assert cli.main(["social", "accounts", "list", "--channel", PID]) == 0
    shown = capsys.readouterr().out
    assert "@creator" in shown and "tiktok" in shown
    capsys.readouterr()
    assert cli.main(["social", "accounts", "list", "--channel", PID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [ACCOUNT]


def test_disconnect_without_yes_refuses_on_a_non_tty(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(delete_social_account={"disconnected": True}))
    rc = cli.main(["social", "accounts", "disconnect", "--channel", PID, "--platform", "tiktok"])
    assert rc != 0 and not any(c[0] == "delete_social_account" for c in fake.calls)


def test_disconnect_with_yes_calls_the_delete(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(delete_social_account={"channel_id": PID, "platform": "tiktok", "disconnected": True}))
    rc = cli.main(["social", "accounts", "disconnect", "--channel", PID, "--platform", "tiktok", "--yes", "--json"])
    assert rc == 0 and fake.calls == [("delete_social_account", (PID, "tiktok"), {})]
    assert json.loads(capsys.readouterr().out)["disconnected"] is True


def test_post_create_sends_platform_privacy_and_a_timezone_aware_time(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(create_publication=POST_OBJ))
    rc = cli.main(
        ["social", "post", "create", "job-1", "--platform", "tiktok", "--title", "Tides",
         "--publish-at", "2026-11-02T09:00:00-07:00"]
    )  # fmt: skip
    assert rc == 0
    body = fake.calls[0][1][0]
    assert body == {
        "job_id": "job-1",
        "platform": "tiktok",
        "privacy": "private",
        "title": "Tides",
        "publish_at": "2026-11-02T09:00:00-07:00",
    }


def test_post_create_refuses_a_naive_time_without_calling_the_api(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(create_publication=POST_OBJ))
    with pytest.raises(SystemExit) as exc:
        cli.main(["social", "post", "create", "job-1", "--platform", "tiktok", "--publish-at", "2026-11-02T09:00:00"])
    assert exc.value.code == 2 and fake.calls == []


def test_post_create_next_slot_and_publish_at_are_exclusive(console, use_client):  # noqa: F811
    use_client(FakeClient(create_publication=POST_OBJ))
    with pytest.raises(SystemExit) as exc:
        cli.main(["social", "post", "create", "job-1", "--platform", "tiktok", "--next-slot",
                  "--publish-at", "2026-11-02T09:00:00-07:00"])  # fmt: skip
    assert exc.value.code == 2


def test_post_create_json_is_one_document(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(create_publication=POST_OBJ))
    assert cli.main(["social", "post", "create", "job-1", "--platform", "tiktok", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == POST


def test_post_list_passes_the_filters(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(social_posts=[POST_OBJ]))
    assert cli.main(["social", "post", "list", "--platform", "tiktok", "--state", "approved", "--limit", "5"]) == 0
    assert fake.calls == [
        ("social_posts", (), {"channel_id": None, "platform": "tiktok", "state": "approved", "limit": 5})
    ]


def test_post_show_prints_the_record(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(publication=POST_OBJ))
    assert cli.main(["social", "post", "show", POST, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["platform"] == "tiktok"


def test_approve_without_yes_sends_nothing_and_says_what_it_would_approve(console, use_client, capsys):  # noqa: F811
    fake = use_client(FakeClient(publication=POST_OBJ, publication_action=POST_OBJ))
    rc = cli.main(["social", "post", "approve", POST])
    err = capsys.readouterr().err
    assert rc != 0 and not any(c[0] == "publication_action" for c in fake.calls)
    assert "--yes" in err and "metadata version 2" in err


def test_approve_with_yes_sends_the_exact_version_and_checksum(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(publication=POST_OBJ, publication_action={**POST_OBJ, "state": "approved"}))
    assert cli.main(["social", "post", "approve", POST, "--yes"]) == 0
    action = next(c for c in fake.calls if c[0] == "publication_action")
    assert action[1] == (POST, "approve", {"metadata_version": 2, "artifact_sha256": "a" * 64})


def test_schedule_needs_a_time_or_clear(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(update_publication=POST_OBJ))
    assert cli.main(["social", "post", "schedule", POST]) != 0
    assert fake.calls == []


def test_schedule_sets_and_clears_the_time(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(update_publication=POST_OBJ))
    assert cli.main(["social", "post", "schedule", POST, "--at", "2026-11-02T09:00:00-07:00"]) == 0
    assert cli.main(["social", "post", "schedule", POST, "--clear"]) == 0
    assert fake.calls[0][1] == (POST, {"publish_at": "2026-11-02T09:00:00-07:00"})
    assert fake.calls[1][1] == (POST, {"publish_at": None})


def test_cancel_with_yes_reports_the_note(console, use_client):  # noqa: F811
    fake = use_client(
        FakeClient(
            publication_action={"publication": {**POST_OBJ, "state": "canceled"}, "note": "canceled before send"}
        )
    )
    assert cli.main(["social", "post", "cancel", POST, "--yes"]) == 0
    assert fake.calls == [("publication_action", (POST, "cancel"), {})]
    assert "canceled before send" in _out(console)


def test_submit_sends_the_draft_for_review(console, use_client):  # noqa: F811
    fake = use_client(FakeClient(publication_action=POST_OBJ))
    assert cli.main(["social", "post", "submit", POST]) == 0
    assert fake.calls == [("publication_action", (POST, "submit"), {})]


def test_a_server_refusal_exits_with_the_mapped_code(console, use_client, capsys):  # noqa: F811
    use_client(FakeClient(publication=ClientError("HTTP 404: publication not found", status=404)))
    rc = cli.main(["social", "post", "show", POST, "--json"])
    assert rc == 4
    streams = capsys.readouterr()
    assert streams.out == ""
    assert json.loads(streams.err)


def test_the_social_group_is_in_the_help(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["social", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "accounts" in out and "post" in out


def test_connect_x_and_linkedin_accounts_via_cli(console, use_client, tmp_path, capsys):  # noqa: F811
    x_acct = {**ACCOUNT, "platform": "x", "account_name": "studio_x"}
    fake_x = use_client(FakeClient(put_social_account=x_acct))
    rc = cli.main(
        [
            "social",
            "accounts",
            "connect",
            "--channel",
            PID,
            "--platform",
            "x",
            "--name",
            "studio_x",
            "--token-file",
            str(_token_file(tmp_path)),
            "--json",
        ]
    )
    assert rc == 0
    assert fake_x.calls[0][1] == (PID, "x", {"account_name": "studio_x", "account_id": None, "access_token": TOKEN})
    out_x = capsys.readouterr().out
    assert json.loads(out_x)["platform"] == "x" and TOKEN not in out_x

    li_acct = {**ACCOUNT, "platform": "linkedin", "account_name": "acme-video", "account_id": "urn:li:organization:42"}
    fake_li = use_client(FakeClient(put_social_account=li_acct))
    rc = cli.main(
        [
            "social",
            "accounts",
            "connect",
            "--channel",
            PID,
            "--platform",
            "linkedin",
            "--name",
            "acme-video",
            "--account-id",
            "urn:li:organization:42",
            "--token-file",
            str(_token_file(tmp_path)),
            "--json",
        ]
    )
    assert rc == 0
    assert fake_li.calls[0][1] == (
        PID,
        "linkedin",
        {"account_name": "acme-video", "account_id": "urn:li:organization:42", "access_token": TOKEN},
    )
    out_li = capsys.readouterr().out
    assert json.loads(out_li)["account_id"] == "urn:li:organization:42" and TOKEN not in out_li


def test_accounts_show_json_and_not_found(console, use_client, capsys):  # noqa: F811
    li_acct = {**ACCOUNT, "platform": "linkedin", "account_name": "acme-video", "account_id": "urn:li:person:abc"}
    fake = use_client(FakeClient(social_account=li_acct))
    assert cli.main(["social", "accounts", "show", "--channel", PID, "--platform", "linkedin", "--json"]) == 0
    assert fake.calls == [("social_account", (PID, "linkedin"), {})]
    assert json.loads(capsys.readouterr().out)["platform"] == "linkedin"

    use_client(FakeClient(social_account=ClientError("HTTP 404: platform account not found", status=404)))
    rc = cli.main(["social", "accounts", "show", "--channel", PID, "--platform", "x", "--json"])
    assert rc == 4
    streams = capsys.readouterr()
    assert streams.out == "" and json.loads(streams.err)


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_post_create_and_list_for_x_and_linkedin(console, use_client, capsys, platform):  # noqa: F811
    post = {**POST_OBJ, "platform": platform}
    fake = use_client(FakeClient(create_publication=post, social_posts=[post]))
    assert cli.main(["social", "post", "create", "job-1", "--platform", platform, "--privacy", "public", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["platform"] == platform
    assert cli.main(["social", "post", "list", "--platform", platform, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["platform"] == platform
    assert fake.calls[0][1][0]["platform"] == platform
    assert fake.calls[1][2]["platform"] == platform
