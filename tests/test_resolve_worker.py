import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from video_studio.resolve_mcp_adapter import ResolveMCPError
from video_studio.resolve_worker import ResolveReadWorker
from video_studio.resolve_worker_lock import ResolveLockError


def test_worker_serializes_across_instances_and_releases(tmp_path):
    async def check():
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def slow_read():
            entered.set()
            await finish.wait()
            return {"version": "21.2", "product": "Studio"}

        lock = tmp_path / "resolve.lock"
        adapter = SimpleNamespace(get_version=AsyncMock(side_effect=slow_read))
        first = ResolveReadWorker(adapter, lock)
        second = ResolveReadWorker(adapter, lock)
        running = asyncio.create_task(first.get_version())
        await entered.wait()
        with pytest.raises(ResolveLockError, match="busy"):
            await second.get_version()
        finish.set()
        assert (await running)["version"] == "21.2"
        assert (await second.get_version())["product"] == "Studio"

    asyncio.run(check())


def test_worker_releases_lock_on_error(tmp_path):
    async def check():
        lock = tmp_path / "resolve.lock"
        broken = ResolveReadWorker(SimpleNamespace(get_version=AsyncMock(side_effect=RuntimeError("failed"))), lock)
        with pytest.raises(RuntimeError, match="failed"):
            await broken.get_version()
        working = ResolveReadWorker(SimpleNamespace(get_version=AsyncMock(return_value={"version": "21"})), lock)
        assert (await working.get_version())["version"] == "21"

    asyncio.run(check())


def test_worker_releases_lock_on_cancel(tmp_path):
    async def check():
        entered = asyncio.Event()

        async def slow_read():
            entered.set()
            await asyncio.Event().wait()

        path = tmp_path / "resolve.lock"
        worker = ResolveReadWorker(SimpleNamespace(get_version=AsyncMock(side_effect=slow_read)), path)
        task = asyncio.create_task(worker.get_version())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        next_worker = ResolveReadWorker(SimpleNamespace(get_version=AsyncMock(return_value={"version": "21"})), path)
        assert (await next_worker.get_version())["version"] == "21"

    asyncio.run(check())


def test_project_identity_mismatch_fails_closed(tmp_path):
    adapter = SimpleNamespace(get_current_project=AsyncMock(return_value={"id": "project_b", "name": "Private"}))
    worker = ResolveReadWorker(adapter, tmp_path / "resolve.lock")
    with pytest.raises(ResolveMCPError, match="does not match") as error:
        asyncio.run(worker.check_current_project("project_a"))
    assert "Private" not in str(error.value)
    assert asyncio.run(worker.check_current_project("project_b"))


def test_render_inspection_checks_project_first(tmp_path):
    async def check():
        adapter = SimpleNamespace(
            get_current_project=AsyncMock(return_value={"id": "project_b", "name": "Private"}),
            _get_render_formats=AsyncMock(return_value={"MP4": "mp4"}),
            _get_render_codecs=AsyncMock(return_value={"H.264": "H264"}),
        )
        worker = ResolveReadWorker(adapter, tmp_path / "resolve.lock")
        with pytest.raises(ResolveMCPError):
            await worker.inspect_render_formats("project_a")
        adapter._get_render_formats.assert_not_awaited()
        assert await worker.inspect_render_formats("project_b") == {"mp4": {"H.264": "H264"}}
        adapter._get_render_codecs.assert_awaited_once_with("mp4")

    asyncio.run(check())
