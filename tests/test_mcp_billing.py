"""MCP read-only billing tools tests (`list_billing_plans`, `get_billing_status`, `get_billing_usage`)."""

from __future__ import annotations

import json
from unittest import mock

import anyio
import pytest

pytest.importorskip("mcp")

from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

from video_studio.client import Client, ClientConfig  # noqa: E402
from video_studio.mcp_server import build_server  # noqa: E402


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


def test_billing_mcp_read_tools_delegation_and_validation():
    api = mock.Mock()
    api.billing_plans_catalog.return_value = [{"id": "creator", "kind": "subscription", "interval": "month"}]
    api.billing_status.return_value = {"plan": "creator", "active": True, "topup_credits_balance": 400}
    api.billing_usage.return_value = {"plan": "creator", "month": "2026-12", "ai_credits": {"used_credits": 10}}

    server = build_server(lambda: api)

    plans = _json_list(_call(server, "list_billing_plans", kind="subscription", interval="month"))
    assert plans == [{"id": "creator", "kind": "subscription", "interval": "month"}]
    api.billing_plans_catalog.assert_called_once_with(kind="subscription", interval="month")

    status = _json(_call(server, "get_billing_status"))
    assert status["plan"] == "creator"
    api.billing_status.assert_called_once_with()

    usage = _json(_call(server, "get_billing_usage", month="2026-12", ledger_limit=10))
    assert usage["month"] == "2026-12"
    api.billing_usage.assert_called_once_with(month="2026-12", ledger_limit=10)

    # Invalid kind / interval rejected before hitting HTTP
    api.reset_mock()
    assert _err(_call(server, "list_billing_plans", kind="bogus"))["code"] == "invalid_input"
    assert _err(_call(server, "list_billing_plans", interval="weekly"))["code"] == "invalid_input"
    api.billing_plans_catalog.assert_not_called()


@pytest.mark.db
def test_billing_mcp_read_tools_against_live_api(client, make_tenant):
    _, headers = make_tenant("mcp-billing", plan="creator")

    def factory() -> Client:
        cfg = ClientConfig("http://testserver", headers["Authorization"][7:])
        client.headers.update(headers)
        return Client(cfg, http=client)

    try:
        server = build_server(factory)
        plans = _json_list(_call(server, "list_billing_plans", kind="topup"))
        assert [p["id"] for p in plans] == ["topup_s", "topup_m", "topup_l"]

        st = _json(_call(server, "get_billing_status"))
        assert st["plan"] == "creator"
        assert st["active"] is True

        us = _json(_call(server, "get_billing_usage"))
        assert us["plan"] == "creator"
        assert us["render"]["plan_limit_seconds"] == 3600
        assert us["ai_credits"]["plan_included_credits"] == 450
    finally:
        client.headers.pop("Authorization", None)
