import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from video_studio.resolve_mcp_adapter import ResolveMCPAdapter, ResolveMCPError
from video_studio.resolve_timeline_plan import CreateTimelinePlan
from video_studio.resolve_worker import ResolveReadWorker


def test_get_version_uses_only_the_read_only_mcp_action():
    result = SimpleNamespace(
        isError=False, structuredContent={"product": "DaVinci Resolve Studio", "version_string": "21.2.0.5"}
    )
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    assert asyncio.run(ResolveMCPAdapter(session).get_version()) == {
        "product": "DaVinci Resolve Studio",
        "version": "21.2.0.5",
    }
    session.call_tool.assert_awaited_once_with("resolve_control", {"action": "get_version"})


def test_get_version_accepts_text_envelope():
    text = json.dumps({"result": {"product": "Studio", "version_string": "21"}})
    result = SimpleNamespace(isError=False, structuredContent=None, content=[SimpleNamespace(type="text", text=text)])
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    assert asyncio.run(ResolveMCPAdapter(session).get_version())["version"] == "21"


@pytest.mark.parametrize("content", [None, {}, [SimpleNamespace(type="text")], [SimpleNamespace(type="text", text=3)]])
def test_get_version_rejects_malformed_text_envelope(content):
    result = SimpleNamespace(isError=False, structuredContent=None, content=content)
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    with pytest.raises(ResolveMCPError, match="invalid response"):
        asyncio.run(ResolveMCPAdapter(session).get_version())


@pytest.mark.parametrize(
    "result",
    [
        SimpleNamespace(isError=True),
        SimpleNamespace(isError=False, structuredContent={"error": "unavailable"}),
        SimpleNamespace(isError=False, structuredContent={"result": {"error": "unavailable"}}),
        SimpleNamespace(isError=False, structuredContent={"product": "Studio"}),
    ],
)
def test_get_version_rejects_errors_and_incomplete_results(result):
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    with pytest.raises(ResolveMCPError):
        asyncio.run(ResolveMCPAdapter(session).get_version())


def test_version_support_preserves_unknown_and_uses_only_read_action():
    response = {"live_version": "21.2.0.5", "support": {"symbol": "Timeline.GetName", "status": "unknown"}}
    mcp_result = SimpleNamespace(isError=False, structuredContent=response)
    session = SimpleNamespace(call_tool=AsyncMock(return_value=mcp_result))
    result = asyncio.run(ResolveMCPAdapter(session).check_version_support("Timeline.GetName", "21.2.0.5"))
    assert result == {"symbol": "Timeline.GetName", "version": "21.2.0.5", "status": "unknown"}
    session.call_tool.assert_awaited_once_with(
        "resolve_control",
        {"action": "check_version_support", "params": {"symbol": "Timeline.GetName", "resolve_version": "21.2.0.5"}},
    )


@pytest.mark.parametrize("symbol,version", [("Timeline.GetName;quit", "21.2"), ("Timeline.GetName", "latest")])
def test_version_support_rejects_bad_inputs_without_calling_server(symbol, version):
    session = SimpleNamespace(call_tool=AsyncMock())
    with pytest.raises(ValueError):
        asyncio.run(ResolveMCPAdapter(session).check_version_support(symbol, version))
    session.call_tool.assert_not_awaited()


def test_version_support_rejects_mismatched_response():
    data = {"live_version": "20.0", "support": {"symbol": "Timeline.GetName", "status": "available"}}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError):
        asyncio.run(ResolveMCPAdapter(session).check_version_support("Timeline.GetName", "21.2"))


@pytest.mark.parametrize("status", [None, [], {}, 1])
def test_version_support_rejects_non_string_status(status):
    data = {"live_version": "21.2", "support": {"symbol": "Timeline.GetName", "status": status}}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError, match="invalid version support evidence"):
        asyncio.run(ResolveMCPAdapter(session).check_version_support("Timeline.GetName", "21.2"))


def test_describe_api_returns_documentation_without_claiming_support():
    data = {"symbol": "Timeline.GetName", "object": "Timeline", "kind": "method", "signatures": ["GetName() -> str"]}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    result = asyncio.run(ResolveMCPAdapter(session).describe_api("Timeline.GetName"))
    assert result == {"symbol": "Timeline.GetName", "signatures": ["GetName() -> str"]}
    session.call_tool.assert_awaited_once_with(
        "resolve_control", {"action": "describe_api", "params": {"symbol": "Timeline.GetName"}}
    )


def test_describe_api_rejects_mismatched_server_result():
    data = {"symbol": "Project.Save", "object": "Project", "kind": "method", "signatures": ["Save()"]}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError, match="invalid API description"):
        asyncio.run(ResolveMCPAdapter(session).describe_api("Timeline.GetName"))


def test_current_project_uses_only_read_operation():
    data = {"id": "project_42", "name": "Cut"}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    assert asyncio.run(ResolveMCPAdapter(session).get_current_project()) == data
    session.call_tool.assert_awaited_once_with("project_manager", {"action": "get_current"})


def test_render_capabilities_use_explicit_read_only_actions():
    async def check():
        session = SimpleNamespace(
            call_tool=AsyncMock(
                side_effect=[
                    SimpleNamespace(isError=False, structuredContent={"formats": {"MP4": "mp4"}}),
                    SimpleNamespace(isError=False, structuredContent={"codecs": {"H.264": "H264"}}),
                ]
            )
        )
        adapter = ResolveMCPAdapter(session)
        assert await adapter._get_render_formats() == {"MP4": "mp4"}
        assert await adapter._get_render_codecs("mp4") == {"H.264": "H264"}
        assert session.call_tool.await_args_list[0].args == ("render", {"action": "get_formats"})
        assert session.call_tool.await_args_list[1].args == (
            "render",
            {"action": "get_codecs", "params": {"format": "mp4"}},
        )

    asyncio.run(check())


@pytest.mark.parametrize(
    "data", [{"formats": None}, {"formats": {"MP4": 12}}, {"formats": {str(i): "x" for i in range(129)}}]
)
def test_render_formats_reject_malformed_response(data):
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError):
        asyncio.run(ResolveMCPAdapter(session)._get_render_formats())


def test_render_codecs_reject_bad_format_without_call():
    session = SimpleNamespace(call_tool=AsyncMock())
    with pytest.raises(ValueError):
        asyncio.run(ResolveMCPAdapter(session)._get_render_codecs("../mp4"))
    session.call_tool.assert_not_awaited()


def test_render_codecs_reject_nested_upstream_error():
    data = {"codecs": {"error": "Resolve codec lookup failed"}}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError, match="invalid render codecs"):
        asyncio.run(ResolveMCPAdapter(session)._get_render_codecs("mp4"))


@pytest.mark.parametrize("count, accepted", [(128, True), (129, False)])
def test_render_codecs_limit_response_entries(count, accepted):
    codecs = {f"Codec {i}": f"codec_{i}" for i in range(count)}
    session = SimpleNamespace(
        call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent={"codecs": codecs}))
    )
    if accepted:
        assert asyncio.run(ResolveMCPAdapter(session)._get_render_codecs("mp4")) == codecs
    else:
        with pytest.raises(ResolveMCPError, match="invalid render codecs"):
            asyncio.run(ResolveMCPAdapter(session)._get_render_codecs("mp4"))


@pytest.mark.parametrize("data", [{"id": "", "name": "Cut"}, {"id": "project_42"}, {"error": "No project"}])
def test_current_project_rejects_incomplete_result(data):
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError):
        asyncio.run(ResolveMCPAdapter(session).get_current_project())


def test_timeline_transport_sends_only_validated_plan():
    data = {
        "success": True,
        "name": "Cut",
        "id": "timeline_1",
        "created_new": True,
        "versioned_name": False,
        "requested_name": "Cut",
    }
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    plan = CreateTimelinePlan("project_1", "Cut", ("clip_1",))
    assert asyncio.run(ResolveMCPAdapter(session)._create_timeline(plan)) == {"id": "timeline_1", "name": "Cut"}
    request = plan.request()
    session.call_tool.assert_awaited_once_with(request["tool"], request["arguments"])


@pytest.mark.parametrize(
    "data",
    [
        {"success": False, "id": "timeline_1", "name": "Cut"},
        {"success": True, "id": "", "name": "Cut"},
        {"success": True, "id": "timeline_1", "name": "Different"},
        {
            "success": True,
            "id": "timeline_1",
            "name": "Cut",
            "created_new": False,
            "versioned_name": False,
            "requested_name": "Cut",
        },
        {
            "success": True,
            "id": "timeline_1",
            "name": "Cut",
            "created_new": True,
            "versioned_name": True,
            "requested_name": "Cut",
        },
    ],
)
def test_timeline_transport_rejects_unverified_results(data):
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False, structuredContent=data)))
    with pytest.raises(ResolveMCPError):
        asyncio.run(ResolveMCPAdapter(session)._create_timeline(CreateTimelinePlan("project_1", "Cut", ("clip_1",))))


@pytest.mark.live
def test_live_upstream_mcp_version(tmp_path):
    """Opt in only with an audited upstream checkout and already-running Resolve."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    server_dir = os.environ.get("RESOLVE_MCP_SERVER_DIR")
    if not server_dir:
        pytest.skip("Set RESOLVE_MCP_SERVER_DIR to the audited upstream checkout")

    async def check():
        params = StdioServerParameters(
            command=sys.executable,
            args=["src/server.py"],
            cwd=server_dir,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "DAVINCI_RESOLVE_MCP_UPDATE_MODE": "never"},
        )
        async with asyncio.timeout(35), stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                worker = ResolveReadWorker(ResolveMCPAdapter(session), tmp_path / "resolve.lock")
                result = await worker.get_version()
                assert result["product"] and result["version"]
                support = await worker.check_version_support("TimelineItem.SetSpeed", result["version"])
                assert support["status"] in {"available", "unavailable", "unknown"}
                description = await worker.describe_api("TimelineItem.SetSpeed")
                assert description["symbol"] == "TimelineItem.SetSpeed" and description["signatures"]

    asyncio.run(check())
