import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from video_studio.resolve_fence import ResolveOutcomeUnknown
from video_studio.resolve_mcp_adapter import ResolveMCPError
from video_studio.resolve_timeline_executor import TimelineExecutor
from video_studio.resolve_timeline_plan import CreateTimelinePlan
from video_studio.resolve_worker_lock import ResolveLockError, resolve_worker_lock


def fixtures(tmp_path):
    plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
    adapter = SimpleNamespace(
        get_current_project=AsyncMock(return_value={"id": "project_a", "name": "A"}),
        _create_timeline=AsyncMock(return_value={"id": "timeline_1", "name": "Cut"}),
    )
    auth = SimpleNamespace(authorize=AsyncMock(return_value=True))
    journal = SimpleNamespace(dispatch=AsyncMock(return_value=True), applied=AsyncMock(), unknown=AsyncMock())
    executor = TimelineExecutor(adapter, auth, journal, tmp_path / "resolve.lock", allow_experimental_mutation=True)
    return plan, adapter, auth, journal, executor


def test_mutation_is_disabled_by_default(tmp_path):
    plan, adapter, auth, journal, _ = fixtures(tmp_path)
    executor = TimelineExecutor(adapter, auth, journal, tmp_path / "resolve.lock")
    with pytest.raises(ResolveMCPError, match="mutations are disabled"):
        asyncio.run(executor.create("tenant_a", "op_1", plan))
    auth.authorize.assert_not_awaited()
    adapter.get_current_project.assert_not_awaited()
    journal.dispatch.assert_not_awaited()
    adapter._create_timeline.assert_not_awaited()


def test_create_requires_guard_and_records_dispatch_before_remote_call(tmp_path):
    async def check():
        plan, adapter, auth, journal, executor = fixtures(tmp_path)

        async def call(_plan):
            auth.authorize.assert_awaited_once_with("tenant_a", plan)
            journal.dispatch.assert_awaited_once_with(
                "tenant_a", "op_1", plan.fingerprint(), recovery_intent=plan.recovery_record()
            )
            return {"id": "timeline_1", "name": "Cut"}

        adapter._create_timeline.side_effect = call
        result = await executor.create("tenant_a", "op_1", plan)
        assert result.id == "timeline_1" and result.cancellation_requested is False
        journal.applied.assert_awaited_once_with("tenant_a", "op_1", "timeline_1")
        journal.unknown.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["unauthorized", "wrong_project", "duplicate"])
def test_rejected_operations_do_not_call_mutation(tmp_path, failure):
    async def check():
        plan, adapter, auth, journal, executor = fixtures(tmp_path)
        if failure == "unauthorized":
            auth.authorize.return_value = False
        elif failure == "wrong_project":
            adapter.get_current_project.return_value = {"id": "other", "name": "Private"}
        else:
            journal.dispatch.return_value = False
        with pytest.raises((PermissionError, ResolveMCPError)):
            await executor.create("tenant_a", "op_1", plan)
        adapter._create_timeline.assert_not_awaited()
        journal.applied.assert_not_awaited()
        journal.unknown.assert_not_awaited()

    asyncio.run(check())


def test_uncertain_remote_failure_is_recorded_without_retry(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        adapter._create_timeline.side_effect = ConnectionError("connection lost")
        with pytest.raises(ResolveOutcomeUnknown):
            await executor.create("tenant_a", "op_1", plan)
        adapter._create_timeline.assert_awaited_once()
        journal.unknown.assert_awaited_once_with("tenant_a", "op_1")
        journal.applied.assert_not_awaited()

    asyncio.run(check())


def test_cancellation_during_unknown_recording_is_preserved(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        adapter._create_timeline.side_effect = ConnectionError("connection lost")
        entered, finish = asyncio.Event(), asyncio.Event()

        async def persist(*_args):
            entered.set()
            await finish.wait()

        journal.unknown.side_effect = persist
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ResolveLockError), resolve_worker_lock(tmp_path / "resolve.lock", timeout=0):
            pass
        finish.set()
        with pytest.raises(ResolveOutcomeUnknown) as error:
            await pending
        assert error.value.cancellation_requested is True
        assert isinstance(error.value.__cause__, ConnectionError)
        journal.unknown.assert_awaited_once_with("tenant_a", "op_1")

    asyncio.run(check())


def test_cancellation_survives_remote_and_unknown_journal_failures(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def remote(_plan):
            entered.set()
            await finish.wait()
            raise ConnectionError("connection lost")

        adapter._create_timeline.side_effect = remote
        journal.unknown.side_effect = OSError("journal unavailable")
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        finish.set()
        with pytest.raises(ResolveOutcomeUnknown) as error:
            await pending
        assert error.value.cancellation_requested is True
        assert isinstance(error.value.__cause__, OSError)

    asyncio.run(check())


def test_journal_dispatch_failure_never_calls_resolve(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        journal.dispatch.side_effect = ConnectionError("journal unavailable")
        with pytest.raises(ResolveOutcomeUnknown) as error:
            await executor.create("tenant_a", "op_1", plan)
        assert isinstance(error.value.__cause__, ConnectionError)
        adapter._create_timeline.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("admitted", [True, False])
def test_cancellation_during_dispatch_settles_without_remote_mutation(tmp_path, admitted):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def dispatch(*_args, **_kwargs):
            entered.set()
            await finish.wait()
            return admitted

        journal.dispatch.side_effect = dispatch
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ResolveLockError), resolve_worker_lock(tmp_path / "resolve.lock", timeout=0):
            pass
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
        adapter._create_timeline.assert_not_awaited()
        if admitted:
            journal.unknown.assert_awaited_once_with("tenant_a", "op_1")
        else:
            journal.unknown.assert_not_awaited()

    asyncio.run(check())


def test_cancelled_dispatch_retains_cancellation_when_journal_fails(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def dispatch(*_args, **_kwargs):
            entered.set()
            await finish.wait()
            return True

        journal.dispatch.side_effect = dispatch
        journal.unknown.side_effect = OSError("journal unavailable")
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        finish.set()
        with pytest.raises(ResolveOutcomeUnknown) as error:
            await pending
        assert error.value.cancellation_requested is True
        adapter._create_timeline.assert_not_awaited()

    asyncio.run(check())


def test_result_persistence_failure_is_unknown_and_does_not_retry(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        journal.applied.side_effect = ConnectionError("journal unavailable")
        with pytest.raises(ResolveOutcomeUnknown):
            await executor.create("tenant_a", "op_1", plan)
        adapter._create_timeline.assert_awaited_once()
        journal.dispatch.assert_awaited_once()

    asyncio.run(check())


def test_cancellation_survives_successful_remote_call_and_journal_failure(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def remote(_plan):
            entered.set()
            await finish.wait()
            return {"id": "timeline_1", "name": "Cut"}

        adapter._create_timeline.side_effect = remote
        journal.applied.side_effect = OSError("journal unavailable")
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        finish.set()
        with pytest.raises(ResolveOutcomeUnknown) as error:
            await pending
        assert error.value.cancellation_requested is True
        assert isinstance(error.value.__cause__, OSError)
        adapter._create_timeline.assert_awaited_once()

    asyncio.run(check())


def test_cancellation_waits_for_result_and_records_it_under_lock(tmp_path):
    async def check():
        plan, adapter, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def delayed(_plan):
            entered.set()
            await finish.wait()
            return {"id": "timeline_1", "name": "Cut"}

        adapter._create_timeline.side_effect = delayed
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        with pytest.raises(ResolveLockError), resolve_worker_lock(tmp_path / "resolve.lock", timeout=0):
            pass
        finish.set()
        result = await pending
        assert result.cancellation_requested is True
        journal.applied.assert_awaited_once_with("tenant_a", "op_1", "timeline_1")

    asyncio.run(check())


def test_cancellation_during_result_persistence_waits_for_journal(tmp_path):
    async def check():
        plan, _, _, journal, executor = fixtures(tmp_path)
        entered, finish = asyncio.Event(), asyncio.Event()

        async def persist(*_args):
            entered.set()
            await finish.wait()

        journal.applied.side_effect = persist
        pending = asyncio.create_task(executor.create("tenant_a", "op_1", plan))
        await entered.wait()
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done()
        with pytest.raises(ResolveLockError), resolve_worker_lock(tmp_path / "resolve.lock", timeout=0):
            pass
        finish.set()
        result = await pending
        assert result.cancellation_requested is True
        journal.applied.assert_awaited_once()

    asyncio.run(check())
