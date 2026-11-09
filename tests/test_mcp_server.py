"""MCP server (VS-07-009): real MCP client session, tools answered by the real API through the tenant's key."""

import json
from pathlib import Path
from unittest import mock

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402

TOOLS = {
    "create_job",
    "job_status",
    "job_files",
    "list_templates",
    "list_voices",
    "list_presets",
    "create_preset",
    "delete_preset",
    "suggest_clips",
    "list_assets",
    "upload_asset",
    "delete_asset",
}


def _server(client, headers):
    """Client's HTTP goes to the FastAPI test client, so every call runs the real auth and routes."""

    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        client.headers.update(headers)
        return Client(cfg, http=client)

    return build_server(factory)


def _call(server, tool: str, /, **arguments):
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            return await session.call_tool(tool, arguments)

    return anyio.run(go)


def _json(result):
    assert not result.isError, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
def isolated_client(client):
    yield client
    client.headers.pop("Authorization", None)


def test_lists_the_tools_with_schemas():
    async def go():
        async with create_connected_server_and_client_session(build_server(mock.Mock)._mcp_server) as session:
            return (await session.list_tools()).tools

    tools = {t.name: t for t in anyio.run(go)}
    assert set(tools) == TOOLS
    assert tools["create_job"].inputSchema["required"] == ["topic"]
    assert "webhook_url" in tools["create_job"].inputSchema["properties"]
    assert all(t.description for t in tools.values())


def test_create_status_files_through_the_api(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, headers = make_tenant("mcp")
    server = _server(isolated_client, headers)

    job = _json(_call(server, "create_job", topic="How tides work", idempotency_key="mcp-1"))
    assert job["status"] == "queued"
    assert _json(_call(server, "create_job", topic="How tides work", idempotency_key="mcp-1"))["id"] == job["id"]
    assert _json(_call(server, "job_status", job_id=job["id"]))["topic"] == "How tides work"

    early = _call(server, "job_files", job_id=job["id"])
    assert early.isError and "409" in early.content[0].text


def test_templates_and_voices(isolated_client, make_tenant):
    _, headers = make_tenant("mcp-lists")
    server = _server(isolated_client, headers)
    result = _call(server, "list_templates")
    assert not result.isError and "bold" in " ".join(c.text for c in result.content)
    assert not _call(server, "list_voices").isError


def test_presets_through_the_api(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    monkeypatch.setattr("video_studio.voices.check_choice", lambda settings, voice: None)
    _, headers = make_tenant("mcp-presets")
    server = _server(isolated_client, headers)
    made = _json(_call(server, "create_preset", kind="preset", name="Daily", config={"template": "minimal"}))
    assert made["kind"] == "preset"
    # A list result arrives as one content block per item.
    assert [json.loads(c.text)["id"] for c in _call(server, "list_presets", kind="preset").content] == [made["id"]]
    assert _call(server, "list_presets", kind="brand_kit").content == []
    job = _json(_call(server, "create_job", topic="How tides work", preset_id=made["id"]))
    assert job["template"] == "minimal" and job["options"]["preset"]["id"] == made["id"]
    assert _json(_call(server, "delete_preset", preset_id=made["id"]))["id"] == made["id"]


def test_other_tenants_job_is_a_tool_error(isolated_client, make_tenant, monkeypatch):
    monkeypatch.setattr("video_studio.worker.enqueue", mock.Mock())
    _, owner = make_tenant("mcp-owner")
    job = isolated_client.post("/v1/jobs", json={"topic": "How tides work"}, headers=owner).json()
    _, other = make_tenant("mcp-other")
    result = _call(_server(isolated_client, other), "job_status", job_id=job["id"])
    assert result.isError and "404" in result.content[0].text


def test_bad_key_is_a_tool_error(isolated_client):
    result = _call(_server(isolated_client, {"Authorization": "Bearer nope"}), "list_templates")
    assert result.isError and "401" in result.content[0].text


def test_server_reads_key_from_config_when_called(monkeypatch):
    """A missing key is reported per call, as a tool error, so the agent can tell the user what to set."""
    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/config.json"))
    result = _call(build_server(), "list_templates")
    assert result.isError and "VS_API_KEY" in result.content[0].text


def test_main_exits_with_a_message_without_credentials(monkeypatch):
    from video_studio.mcp_server import main

    monkeypatch.delenv("VS_API_URL", raising=False)
    monkeypatch.delenv("VS_API_KEY", raising=False)
    monkeypatch.setattr("video_studio.client.CONFIG_PATH", Path("/nonexistent/config.json"))
    with pytest.raises(SystemExit, match="VS_API_KEY"):
        main()


def test_suggest_clips_through_the_api(isolated_client, make_tenant):
    _, headers = make_tenant("mcp-clips")
    server = _server(isolated_client, headers)
    srt = "1\n00:00:00,000 --> 00:00:30,000\nWhy do 90% of creators fail? They never plan.\n"
    out = _json(_call(server, "suggest_clips", srt=srt, min_seconds=15, max_seconds=60, count=2))
    assert out["clips"][0]["virality"]["total"] >= 0


def test_asset_tools_call_the_client(tmp_path):
    api = mock.Mock()
    api.assets.return_value = [{"name": "a.mp4"}]
    api.upload_asset.return_value = {"name": "sea.mp4"}
    api.delete_asset.return_value = {"deleted": "sea.mp4"}
    server = build_server(lambda: api)
    clip = tmp_path / "sea.mp4"
    assert _json(_call(server, "list_assets")) == {"name": "a.mp4"}  # one content block per list item
    assert _json(_call(server, "upload_asset", path=str(clip), tags="ocean", license="CC0")) == {"name": "sea.mp4"}
    api.upload_asset.assert_called_once_with(clip, "ocean", "CC0", "")
    assert _json(_call(server, "delete_asset", name="sea.mp4")) == {"deleted": "sea.mp4"}
    api.delete_asset.assert_called_once_with("sea.mp4")
