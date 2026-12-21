import asyncio

import pytest

from video_studio.resolve_fence import ResolveOutcomeUnknown, settle_before_cancellation
from video_studio.resolve_worker_lock import ResolveLockError, resolve_worker_lock


def test_caller_cancellation_does_not_cancel_inflight_operation():
    async def check():
        started = asyncio.Event()
        release = asyncio.Event()

        async def operation():
            started.set()
            await release.wait()
            return "verified-result"

        waiting = asyncio.create_task(settle_before_cancellation(operation()))
        await started.wait()
        waiting.cancel()
        await asyncio.sleep(0)
        assert not waiting.done()
        waiting.cancel()
        await asyncio.sleep(0)
        assert not waiting.done()
        release.set()
        result = await waiting
        assert result.value == "verified-result"
        assert result.cancellation_requested is True

    asyncio.run(check())


def test_operation_cancellation_is_unknown():
    async def check():
        async def operation():
            raise asyncio.CancelledError

        with pytest.raises(ResolveOutcomeUnknown):
            await settle_before_cancellation(operation())

    asyncio.run(check())


def test_failure_after_caller_cancellation_is_not_reported_as_success():
    async def check():
        started = asyncio.Event()
        release = asyncio.Event()

        async def operation():
            started.set()
            await release.wait()
            raise RuntimeError("transport lost")

        waiting = asyncio.create_task(settle_before_cancellation(operation()))
        await started.wait()
        waiting.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(ResolveOutcomeUnknown, match="without a confirmed outcome") as error:
            await waiting
        assert error.value.cancellation_requested is True
        assert isinstance(error.value.__cause__, RuntimeError)

    asyncio.run(check())


def test_transport_failure_without_caller_cancellation_is_unknown():
    async def check():
        async def operation():
            raise ConnectionError("connection lost")

        with pytest.raises(ResolveOutcomeUnknown) as error:
            await settle_before_cancellation(operation())
        assert error.value.cancellation_requested is False
        assert isinstance(error.value.__cause__, ConnectionError)

    asyncio.run(check())


def test_normal_operation_result_has_no_cancellation():
    async def check():
        async def operation():
            return 7

        result = await settle_before_cancellation(operation())
        assert result.value == 7
        assert result.cancellation_requested is False

    asyncio.run(check())


def test_worker_can_hold_lock_until_cancelled_call_settles(tmp_path):
    async def check():
        started = asyncio.Event()
        release = asyncio.Event()
        path = tmp_path / "resolve.lock"

        async def operation():
            started.set()
            await release.wait()
            return "done"

        async def worker():
            with resolve_worker_lock(path, timeout=0):
                return await settle_before_cancellation(operation())

        running = asyncio.create_task(worker())
        await started.wait()
        running.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ResolveLockError, match="busy"), resolve_worker_lock(path, timeout=0):
            pass
        release.set()
        assert (await running).cancellation_requested
        with resolve_worker_lock(path, timeout=0):
            pass

    asyncio.run(check())
