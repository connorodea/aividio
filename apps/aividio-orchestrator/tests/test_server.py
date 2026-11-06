import asyncio

from lanes_mcp.guards import Refused
from lanes_mcp.server import TOOL_NAMES, build_server


class FakeService:
    def list(self):
        return [{"lane": "smoke"}]

    def launch(self, lane_id):
        raise Refused("orchestrator paused (PAUSE file present)")


def test_tools_registered():
    server = build_server(FakeService())
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == set(TOOL_NAMES)


def test_refused_becomes_structured_reply():
    server = build_server(FakeService())
    out = asyncio.run(server.call_tool("lane_launch", {"lane_id": "smoke"}))
    text = str(out)
    assert "refused" in text and "paused" in text
