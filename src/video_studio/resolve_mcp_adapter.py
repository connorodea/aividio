"""Narrow adapter for a locally managed DaVinci Resolve MCP session.

The caller owns the MCP session and transport. This initial slice exposes only
application identity; it must not be wired directly to a multi-tenant API.
"""

import json
import re
from typing import Any, Protocol

from video_studio.resolve_timeline_plan import CreateTimelinePlan


class ResolveMCPError(RuntimeError):
    """The MCP server refused a request or returned an unexpected result."""


class MCPSession(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


class ResolveMCPAdapter:
    """Use explicit methods instead of passing arbitrary tool calls to Resolve."""

    def __init__(self, session: MCPSession):
        self._session = session

    @staticmethod
    def _validate_symbol(symbol: str) -> None:
        if not isinstance(symbol, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*\.[A-Za-z][A-Za-z0-9_]*", symbol):
            raise ValueError("symbol must be a qualified Resolve API method")

    async def _call_action(self, arguments: dict[str, Any], *, tool: str = "resolve_control") -> dict[str, Any]:
        result = await self._session.call_tool(tool, arguments)
        if getattr(result, "isError", False):
            raise ResolveMCPError("Resolve MCP request failed")
        data = getattr(result, "structuredContent", None)
        if data is None:
            content = getattr(result, "content", [])
            if not isinstance(content, list) or len(content) != 1 or getattr(content[0], "type", None) != "text":
                raise ResolveMCPError("Resolve MCP returned an invalid response")
            try:
                data = json.loads(getattr(content[0], "text", None))
            except (TypeError, ValueError) as exc:
                raise ResolveMCPError("Resolve MCP returned an invalid response") from exc
        if not isinstance(data, dict) or data.get("error"):
            raise ResolveMCPError("Resolve MCP request failed")
        # Some FastMCP transports wrap a tool result in a result field.
        if set(data) == {"result"} and isinstance(data["result"], dict):
            data = data["result"]
        if data.get("error"):
            raise ResolveMCPError("Resolve MCP request failed")
        return data

    async def get_version(self) -> dict[str, str]:
        data = await self._call_action({"action": "get_version"})
        if not all(isinstance(data.get(k), str) and data[k] for k in ("product", "version_string")):
            raise ResolveMCPError("Resolve MCP returned an invalid version response")
        return {"product": data["product"], "version": data["version_string"]}

    async def check_version_support(self, symbol: str, version: str) -> dict[str, str]:
        """Report recorded version evidence, without claiming a feature was tested."""
        self._validate_symbol(symbol)
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", version):
            raise ValueError("version must be a dotted numeric version")
        data = await self._call_action(
            {"action": "check_version_support", "params": {"symbol": symbol, "resolve_version": version}}
        )
        support = data.get("support")
        if (
            data.get("live_version") != version
            or not isinstance(support, dict)
            or support.get("symbol") != symbol
            or not isinstance(support.get("status"), str)
            or support.get("status") not in {"available", "unavailable", "unknown"}
        ):
            raise ResolveMCPError("Resolve MCP returned invalid version support evidence")
        return {"symbol": symbol, "version": version, "status": support["status"]}

    async def describe_api(self, symbol: str) -> dict[str, Any]:
        """Read upstream's documented signature, without claiming implementation support."""
        self._validate_symbol(symbol)
        data = await self._call_action({"action": "describe_api", "params": {"symbol": symbol}})
        signatures = data.get("signatures")
        if (
            data.get("symbol") != symbol
            or data.get("kind") != "method"
            or data.get("object") != symbol.split(".", 1)[0]
            or not isinstance(signatures, list)
            or not signatures
            or not all(isinstance(signature, str) and signature for signature in signatures)
        ):
            raise ResolveMCPError("Resolve MCP returned an invalid API description")
        return {"symbol": symbol, "signatures": signatures}

    async def get_current_project(self) -> dict[str, str]:
        """Read current Resolve project identity; the caller must enforce tenant ownership."""
        data = await self._call_action({"action": "get_current"}, tool="project_manager")
        if not all(isinstance(data.get(key), str) and data[key] for key in ("id", "name")):
            raise ResolveMCPError("Resolve MCP returned an invalid current project")
        return {"id": data["id"], "name": data["name"]}

    async def _get_render_formats(self) -> dict[str, str]:
        """Read advertised formats; this does not prove a render can succeed."""
        data = await self._call_action({"action": "get_formats"}, tool="render")
        formats = data.get("formats")
        if (
            not isinstance(formats, dict)
            or len(formats) > 128
            or not all(
                isinstance(name, str) and name and isinstance(value, str) and value for name, value in formats.items()
            )
        ):
            raise ResolveMCPError("Resolve MCP returned invalid render formats")
        return dict(formats)

    async def _get_render_codecs(self, format_id: str) -> dict[str, str]:
        if not isinstance(format_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", format_id):
            raise ValueError("invalid render format identifier")
        data = await self._call_action({"action": "get_codecs", "params": {"format": format_id}}, tool="render")
        codecs = data.get("codecs")
        # Upstream nests a caught Resolve exception inside the codecs object.
        if (
            not isinstance(codecs, dict)
            or len(codecs) > 128
            or "error" in codecs
            or not all(
                isinstance(name, str) and name and isinstance(value, str) and value for name, value in codecs.items()
            )
        ):
            raise ResolveMCPError("Resolve MCP returned invalid render codecs")
        return dict(codecs)

    async def _create_timeline(self, plan: CreateTimelinePlan) -> dict[str, str]:
        """Dispatch only from a trusted, authorized, journaled and locked worker."""
        request = plan.request()
        data = await self._call_action(request["arguments"], tool=request["tool"])
        if (
            data.get("success") is not True
            or data.get("created_new") is not True
            or data.get("versioned_name") is not False
            or data.get("requested_name") != plan.name
            or data.get("name") != plan.name
            or not isinstance(data.get("id"), str)
            or not data["id"]
        ):
            raise ResolveMCPError("Resolve MCP returned an invalid timeline result")
        return {"id": data["id"], "name": data["name"]}
