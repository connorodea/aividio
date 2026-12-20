import asyncio

from mcp.server.mcpserver import MCPServer

from lanes_mcp.guards import Refused
from lanes_mcp.server import TOOL_NAMES, build_server


class FakeService:
    def list(self):
        return [{"lane": "smoke"}]

    def launch(self, lane_id):
        raise Refused("orchestrator paused (PAUSE file present)")


def test_server_is_mcp2_mcpserver():
    assert isinstance(build_server(FakeService()), MCPServer)


def test_tools_registered():
    server = build_server(FakeService())
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == set(TOOL_NAMES)


def test_refused_becomes_structured_reply():
    server = build_server(FakeService())
    out = asyncio.run(server.call_tool("lane_launch", {"lane_id": "smoke"}))
    text = str(out)
    assert "refused" in text and "paused" in text


_STDIO_SERVER = """
from lanes_mcp.guards import Refused
from lanes_mcp.server import build_server

class S:
    def list(self):
        return [{"lane": "smoke"}]

    def launch(self, lane_id):
        raise Refused("orchestrator paused (PAUSE file present)")

build_server(S()).run()
"""


def test_stdio_round_trip_with_mcp2_client():
    # The deployed server talks stdio to Hermes; prove the mcp 2.x transport end to end.
    import sys

    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-c", _STDIO_SERVER])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            refused = await session.call_tool("lane_launch", {"lane_id": "smoke"})
            return {t.name for t in tools.tools}, str(refused)

    names, refused = asyncio.run(asyncio.wait_for(go(), 60))
    assert names == set(TOOL_NAMES)
    assert "refused" in refused and "paused" in refused
