"""Local, serialized read-only operations for a Resolve MCP worker."""

from pathlib import Path
from typing import Any

from video_studio.resolve_mcp_adapter import ResolveMCPAdapter, ResolveMCPError
from video_studio.resolve_worker_lock import resolve_worker_lock


class ResolveReadWorker:
    """Run explicit read-only operations behind a cooperative host-local lock.

    The caller owns session lifecycle and authorization. This class is not a
    tenant boundary, a durable queue, or a generic MCP dispatch interface.
    """

    def __init__(self, adapter: ResolveMCPAdapter, lock_path: Path):
        self._adapter = adapter
        self._lock_path = lock_path

    async def get_version(self) -> dict[str, str]:
        # Nonblocking acquisition avoids stalling the event loop. The caller
        # can schedule a later retry if a cooperating worker owns the lock.
        with resolve_worker_lock(self._lock_path, timeout=0):
            return await self._adapter.get_version()

    async def check_version_support(self, symbol: str, version: str) -> dict[str, str]:
        with resolve_worker_lock(self._lock_path, timeout=0):
            return await self._adapter.check_version_support(symbol, version)

    async def describe_api(self, symbol: str) -> dict[str, Any]:
        with resolve_worker_lock(self._lock_path, timeout=0):
            return await self._adapter.describe_api(symbol)

    async def get_current_project(self) -> dict[str, str]:
        with resolve_worker_lock(self._lock_path, timeout=0):
            return await self._adapter.get_current_project()

    async def check_current_project(self, expected_id: str) -> bool:
        """Check identity locally; never treat this alone as tenant authorization."""
        if not isinstance(expected_id, str) or not expected_id:
            raise ValueError("expected project ID is required")
        with resolve_worker_lock(self._lock_path, timeout=0):
            current = await self._adapter.get_current_project()
            if current["id"] != expected_id:
                raise ResolveMCPError("Resolve current project does not match the expected project")
            return True

    async def inspect_render_formats(self, expected_id: str) -> dict[str, dict[str, str]]:
        """Inspect one project's advertised formats and codecs, without rendering."""
        if not isinstance(expected_id, str) or not expected_id:
            raise ValueError("expected project ID is required")
        with resolve_worker_lock(self._lock_path, timeout=0):
            current = await self._adapter.get_current_project()
            if current["id"] != expected_id:
                raise ResolveMCPError("Resolve current project does not match the expected project")
            formats = await self._adapter._get_render_formats()
            return {format_id: await self._adapter._get_render_codecs(format_id) for format_id in formats.values()}
