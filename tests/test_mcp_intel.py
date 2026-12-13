"""End-to-end MCP tool tests for trend & idea research (VS-09-008)."""

from __future__ import annotations

import json

import anyio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from tests._youtube_research import VIDEO_ID, YOUTUBE_KEY  # noqa: E402
from tests._youtube_research import install_youtube as install_youtube  # noqa: E402
from video_studio.api import app  # noqa: E402
from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.config import get_settings  # noqa: E402
from video_studio.db import ApiKey, Base, ChannelProfile, Tenant, create_tenant, get_session  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402


def _server(test_client: TestClient, headers: dict[str, str]):
    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        test_client.headers.update(headers)
        return Client(cfg, http=test_client)

    return build_server(factory)


def _call(server, tool: str, /, **arguments):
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


@pytest.fixture
def mcp_intel_api(tmp_path, monkeypatch):
    monkeypatch.setenv("VS_YOUTUBE_DATA_API_KEY", YOUTUBE_KEY)
    monkeypatch.setenv("VS_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    engine = create_engine(f"sqlite:///{tmp_path / 'mcp_intel.sqlite'}")
    Base.metadata.create_all(engine, tables=[Tenant.__table__, ApiKey.__table__, ChannelProfile.__table__])

    def request_db():
        with Session(engine) as db:
            yield db

    def tenant():
        with Session(engine) as db:
            row, api_key = create_tenant(db, "McpIntel", "free")
            tid = row.id
            db.commit()
        return tid, {"Authorization": f"Bearer {api_key}"}

    monkeypatch.setitem(app.dependency_overrides, get_session, request_db)
    with TestClient(app) as test_client:
        yield test_client, tenant
    test_client.headers.pop("Authorization", None)
    engine.dispose()


def test_mcp_intel_tools_lifecycle_and_tenant_isolation(mcp_intel_api, install_youtube):
    test_client, tenant = mcp_intel_api
    _, owner_headers = tenant()
    _, other_headers = tenant()
    install_youtube()

    owner = _server(test_client, owner_headers)
    other = _server(test_client, other_headers)

    trend = _json(_call(owner, "research_trends", queries=["workshop"], per_query=2))
    tid = trend["id"]
    assert trend["source_provider"] == "youtube_data_api_v3"
    assert trend["suggestions"][0]["source"]["video_id"] == VIDEO_ID

    assert [r["id"] for r in _json_list(_call(owner, "list_trend_reports"))] == [tid]
    assert _json(_call(owner, "get_trend_report", report_id=tid))["id"] == tid

    # Cross-tenant 404
    err = _err(_call(other, "get_trend_report", report_id=tid))
    assert err["code"] == "not_found" and err["status"] == 404
    err_del = _err(_call(other, "delete_trend_report", report_id=tid))
    assert err_del["code"] == "not_found" and err_del["status"] == 404

    assert _json(_call(owner, "delete_trend_report", report_id=tid)) == {"deleted": True, "report_id": tid}

    # Outliers + reference + quota
    out = _json(_call(owner, "discover_outliers", queries=["workshop"], per_query=2))
    oid = out["id"]
    assert [r["id"] for r in _json_list(_call(owner, "list_outlier_reports"))] == [oid]
    assert _json(_call(owner, "get_outlier_report", report_id=oid))["id"] == oid
    assert _err(_call(other, "get_outlier_report", report_id=oid))["status"] == 404
    assert _json(_call(owner, "delete_outlier_report", report_id=oid)) == {"deleted": True, "report_id": oid}

    ref = _json(_call(owner, "inspect_reference_video", url=VIDEO_ID))
    assert ref["video_id"] == VIDEO_ID and len(ref["chapters"]) == 2

    quota = _json(_call(owner, "get_research_quota"))
    assert quota["key_source"] == "server" and quota["units_used"] == 210
