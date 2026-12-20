"""MCP social tools (VS-07-010): each tool reaches its Client method, bad ids never reach HTTP, and
connecting a platform token is not an MCP tool (credentials stay on the CLI, docs/MCP.md)."""

from __future__ import annotations

import json
from unittest import mock

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio.mcp_server import build_server  # noqa: E402

PID = "6f1c2a8e-0000-4000-8000-000000000001"
POST = "33333333-3333-4333-8333-333333333333"
JOB = "11111111-1111-4111-8111-111111111111"
POST_OBJ = {"id": POST, "platform": "tiktok", "state": "approved", "metadata_version": 2, "artifact_sha256": "a" * 64}


def _call(client, tool, /, **arguments):
    server = build_server(lambda: client)

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(tool, arguments)

    return anyio.run(go)


def _json(result):
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


def _json_list(result):
    assert not result.isError, result.content
    return [json.loads(block.text) for block in result.content]


def _err(result):
    assert result.isError, result.content
    return json.loads(result.content[0].text)["error"]


def _tools():
    server = build_server(mock.Mock)

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return {t.name for t in (await session.list_tools()).tools}

    return anyio.run(go)


def test_connecting_or_disconnecting_an_account_is_not_an_mcp_tool():
    names = _tools()
    assert {"list_social_accounts", "get_social_account", "create_social_post", "approve_social_post"} <= names
    assert not {n for n in names if "social_account" in n and n not in {"list_social_accounts", "get_social_account"}}


def test_list_accounts_reads_through_the_client():
    client = mock.Mock()
    client.social_accounts.return_value = [{"platform": "tiktok", "account_name": "creator"}]
    assert _json_list(_call(client, "list_social_accounts", channel_id=PID))[0]["account_name"] == "creator"
    client.social_accounts.assert_called_once_with(PID)


def test_create_post_sends_platform_privacy_and_schedule():
    client = mock.Mock()
    client.create_publication.return_value = POST_OBJ
    _json(
        _call(
            client,
            "create_social_post",
            job_id=JOB,
            platform="tiktok",
            privacy="public",
            title="Tides",
            publish_at="2026-11-02T09:00:00-07:00",
        )
    )
    body = client.create_publication.call_args.args[0]
    assert body == {
        "job_id": JOB,
        "platform": "tiktok",
        "privacy": "public",
        "title": "Tides",
        "publish_at": "2026-11-02T09:00:00-07:00",
    }


def test_create_post_rejects_an_unknown_platform_before_any_request():
    client = mock.Mock()
    err = _err(_call(client, "create_social_post", job_id=JOB, platform="myspace"))
    assert err["code"] == "invalid_input"
    client.create_publication.assert_not_called()


def test_a_malformed_job_id_never_reaches_the_api():
    client = mock.Mock()
    err = _err(_call(client, "create_social_post", job_id="not-a-uuid", platform="tiktok"))
    assert "invalid job_id" in err["message"]
    client.create_publication.assert_not_called()


def test_approve_uses_the_record_version_and_checksum_it_reads():
    client = mock.Mock()
    client.publication.return_value = POST_OBJ
    client.publication_action.return_value = {**POST_OBJ, "state": "approved"}
    _json(_call(client, "approve_social_post", post_id=POST))
    client.publication_action.assert_called_once_with(
        POST, "approve", {"metadata_version": 2, "artifact_sha256": "a" * 64}
    )


def test_list_posts_passes_the_filters_through():
    client = mock.Mock()
    client.social_posts.return_value = [POST_OBJ]
    assert (
        _json_list(_call(client, "list_social_posts", platform="tiktok", state="approved", limit=10))[0]["id"] == POST
    )
    client.social_posts.assert_called_once_with(channel_id=None, platform="tiktok", state="approved", limit=10)


def test_schedule_clears_with_null():
    client = mock.Mock()
    client.update_publication.return_value = POST_OBJ
    _json(_call(client, "schedule_social_post", post_id=POST))
    client.update_publication.assert_called_once_with(POST, {"publish_at": None})


def test_submit_and_cancel_are_publication_actions():
    client = mock.Mock()
    client.publication_action.return_value = POST_OBJ
    _json(_call(client, "submit_social_post", post_id=POST))
    _json(_call(client, "cancel_social_post", post_id=POST))
    assert [c.args for c in client.publication_action.call_args_list] == [(POST, "submit"), (POST, "cancel")]


def test_get_post_reads_one_record():
    client = mock.Mock()
    client.publication.return_value = POST_OBJ
    assert _json(_call(client, "get_social_post", post_id=POST))["platform"] == "tiktok"


def test_get_social_account_reads_through_client_and_validates_inputs():
    client = mock.Mock()
    client.social_account.return_value = {"platform": "linkedin", "account_name": "acme", "account_id": "urn:li:org:1"}
    out = _json(_call(client, "get_social_account", channel_id=PID, platform="linkedin"))
    assert out["platform"] == "linkedin"
    client.social_account.assert_called_once_with(PID, "linkedin")

    err = _err(_call(client, "get_social_account", channel_id="../bad", platform="x"))
    assert err["code"] == "invalid_input"


@pytest.mark.parametrize("platform", ["x", "linkedin"])
def test_create_and_list_posts_accept_x_and_linkedin(platform):
    client = mock.Mock()
    client.create_publication.return_value = {**POST_OBJ, "platform": platform}
    client.social_posts.return_value = [{**POST_OBJ, "platform": platform}]
    created = _json(_call(client, "create_social_post", job_id=JOB, platform=platform, privacy="public", title="Hi"))
    assert created["platform"] == platform
    assert client.create_publication.call_args.args[0]["platform"] == platform
    listed = _json_list(_call(client, "list_social_posts", platform=platform))
    assert listed[0]["platform"] == platform
    client.social_posts.assert_called_once_with(channel_id=None, platform=platform, state=None, limit=100)
