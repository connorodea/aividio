import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, event, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from video_studio.db import AgentConversation, AgentRun, Batch, ChannelProfile, Job, JobStatus, Tenant, Upload
from video_studio.resolve_fence import ResolveOutcomeUnknown
from video_studio.resolve_journal import ResolveAttempt, ResolveJobTimelineJournal, ResolveJournal, ResolveJournalError
from video_studio.resolve_mcp_adapter import ResolveMCPError
from video_studio.resolve_timeline_executor import TimelineExecutor
from video_studio.resolve_timeline_plan import CreateTimelinePlan

TENANT_A = "00000000-0000-4000-8000-000000000001"
TENANT_B = "00000000-0000-4000-8000-000000000002"
JOB_A = "00000000-0000-4000-8000-000000000011"
JOB_B = "00000000-0000-4000-8000-000000000012"
JOB_C = "00000000-0000-4000-8000-000000000013"


@pytest.fixture
def journal_store(tmp_path):
    # A dedicated temporary SQLite database; never FilmFusion's configured DB.
    engine = create_engine(f"sqlite:///{tmp_path / 'resolve-journal-test.sqlite'}")
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Tenant.__table__.create(engine)
    Batch.__table__.create(engine)
    Upload.__table__.create(engine)
    ChannelProfile.__table__.create(engine)
    AgentConversation.__table__.create(engine)
    AgentRun.__table__.create(engine)
    Job.__table__.create(engine)
    ResolveAttempt.__table__.create(engine)
    factory = sessionmaker(engine)
    with factory() as db:
        db.add_all([Tenant(id=uuid.UUID(value), name=value, plan="free") for value in (TENANT_A, TENANT_B)])
        db.commit()
        db.add_all(
            [
                Job(id=uuid.UUID(JOB_A), tenant_id=uuid.UUID(TENANT_A), topic="test", status=JobStatus.RUNNING),
                Job(id=uuid.UUID(JOB_B), tenant_id=uuid.UUID(TENANT_B), topic="test", status=JobStatus.RUNNING),
                Job(id=uuid.UUID(JOB_C), tenant_id=uuid.UUID(TENANT_A), topic="test", status=JobStatus.RUNNING),
            ]
        )
        db.commit()
    yield factory
    engine.dispose()


def test_duplicate_dispatch_is_rejected_across_journal_instances(journal_store):
    async def check():
        first = ResolveJournal(journal_store)
        restarted = ResolveJournal(journal_store)
        assert await first.dispatch(TENANT_A, "op_1", "a" * 64)
        assert not await restarted.dispatch(TENANT_A, "op_1", "b" * 64)
        assert await restarted.dispatch(TENANT_B, "op_1", "a" * 64)

    asyncio.run(check())


def test_job_dispatch_is_tenant_scoped_and_retains_intent(journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        journal = ResolveJournal(journal_store)
        with pytest.raises(ResolveJournalError, match="unavailable"):
            await journal.dispatch_for_job(TENANT_B, JOB_A, "op_1", plan)
        with pytest.raises(ResolveJournalError, match="unavailable"):
            await journal.dispatch_for_job(TENANT_A, "00000000-0000-4000-8000-000000000099", "op_1", plan)
        assert await journal.get(TENANT_B, "op_1") is None
        assert await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", plan)
        assert not await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", plan)
        snapshot = await journal.get(TENANT_A, "op_1")
        assert snapshot.job_id == uuid.UUID(JOB_A)
        assert snapshot.validated_recovery_plan() == plan

    asyncio.run(check())


@pytest.mark.parametrize("action", ["applied", "unknown"])
def test_unbound_completion_cannot_finish_a_currently_job_bound_attempt(journal_store, action):
    async def check():
        journal = ResolveJournal(journal_store)
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        assert await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", plan)
        with pytest.raises(ResolveJournalError):
            if action == "applied":
                await journal.applied(TENANT_A, "op_1", "timeline_1")
            else:
                await journal.unknown(TENANT_A, "op_1")
        assert (await journal.get(TENANT_A, "op_1")).status == "dispatched"
        await ResolveJobTimelineJournal(journal, TENANT_A, JOB_A).unknown(TENANT_A, "op_1")
        assert (await journal.get(TENANT_A, "op_1")).status == "unknown"

    asyncio.run(check())


def test_executor_uses_job_bound_journal_without_cross_job_completion(tmp_path, journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        journal = ResolveJournal(journal_store)
        adapter = SimpleNamespace(
            get_current_project=AsyncMock(return_value={"id": "project_a", "name": "A"}),
            _create_timeline=AsyncMock(return_value={"id": "timeline_1", "name": "Cut"}),
        )
        auth = SimpleNamespace(authorize=AsyncMock(return_value=True))
        bound = ResolveJobTimelineJournal(journal, TENANT_A, JOB_A)
        executor = TimelineExecutor(adapter, auth, bound, tmp_path / "resolve.lock", allow_experimental_mutation=True)
        result = await executor.create(TENANT_A, "op_1", plan)
        assert result.id == "timeline_1"
        snapshot = await journal.get(TENANT_A, "op_1")
        assert snapshot.job_id == uuid.UUID(JOB_A) and snapshot.status == "applied"
        assert snapshot.validated_recovery_plan() == plan
        with pytest.raises(ResolveJournalError):
            await bound.unknown(TENANT_B, "op_1")

        assert await journal.dispatch_for_job(TENANT_A, JOB_A, "op_2", plan)
        other_job = ResolveJobTimelineJournal(journal, TENANT_A, JOB_C)
        with pytest.raises(ResolveJournalError):
            await other_job.unknown(TENANT_A, "op_2")
        assert (await journal.get(TENANT_A, "op_2")).status == "dispatched"

    asyncio.run(check())


def test_job_bound_journal_requires_matching_record_and_tenant(journal_store):
    async def check():
        plan = CreateTimelinePlan("p", "Cut", ("c",))
        journal = ResolveJournal(journal_store)
        bound = ResolveJobTimelineJournal(journal, TENANT_A, JOB_A)
        with pytest.raises(ValueError):
            await bound.dispatch(TENANT_A, "op_1", plan.fingerprint())
        with pytest.raises(ResolveJournalError, match="fingerprint"):
            await bound.dispatch(TENANT_A, "op_1", "a" * 64, recovery_intent=plan.recovery_record())
        with pytest.raises(ResolveJournalError, match="tenant"):
            await bound.dispatch(TENANT_B, "op_1", plan.fingerprint(), recovery_intent=plan.recovery_record())
        assert await journal.get(TENANT_A, "op_1") is None

    asyncio.run(check())


@pytest.mark.parametrize(
    "values",
    [
        {"status": JobStatus.QUEUED},
        {"status": JobStatus.SUCCEEDED},
        {"cancel_requested": True},
    ],
)
def test_job_dispatch_rejects_unavailable_jobs(journal_store, values):
    with journal_store() as db:
        db.execute(update(Job).where(Job.id == uuid.UUID(JOB_A)).values(**values))
        db.commit()

    async def check():
        journal = ResolveJournal(journal_store)
        with pytest.raises(ResolveJournalError, match="unavailable"):
            await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", CreateTimelinePlan("p", "Cut", ("c",)))
        assert await journal.get(TENANT_A, "op_1") is None

    asyncio.run(check())


def test_job_readback_rejects_foreign_job_binding(journal_store):
    async def check():
        journal = ResolveJournal(journal_store)
        plan = CreateTimelinePlan("p", "Cut", ("c",))
        assert await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", plan)
        with journal_store() as db:
            db.execute(update(ResolveAttempt).values(job_id=uuid.UUID(JOB_B)))
            db.commit()
        with pytest.raises(ResolveJournalError, match="does not belong"):
            await journal.get(TENANT_A, "op_1")
        foreign = ResolveJobTimelineJournal(journal, TENANT_A, JOB_B)
        with pytest.raises(ResolveJournalError):
            await foreign.unknown(TENANT_A, "op_1")
        with journal_store() as db:
            attempt = db.scalar(select(ResolveAttempt).where(ResolveAttempt.operation_id == "op_1"))
            assert attempt.status == "dispatched"

    asyncio.run(check())


def test_deleted_job_does_not_delete_attempt(journal_store):
    async def check():
        journal = ResolveJournal(journal_store)
        assert await journal.dispatch_for_job(TENANT_A, JOB_A, "op_1", CreateTimelinePlan("p", "Cut", ("c",)))
        with journal_store() as db:
            db.delete(db.get(Job, uuid.UUID(JOB_A)))
            db.commit()
        snapshot = await journal.get(TENANT_A, "op_1")
        assert snapshot.job_id is None and snapshot.status == "dispatched"
        bound = ResolveJobTimelineJournal(journal, TENANT_A, JOB_A)
        with pytest.raises(ResolveJournalError):
            await bound.unknown(TENANT_A, "op_1")

    asyncio.run(check())


def test_parallel_dispatches_have_one_winner(journal_store):
    async def check():
        first, second = ResolveJournal(journal_store), ResolveJournal(journal_store)
        outcomes = await asyncio.gather(
            first.dispatch(TENANT_A, "op_1", "a" * 64), second.dispatch(TENANT_A, "op_1", "a" * 64)
        )
        assert sorted(outcomes) == [False, True]

    asyncio.run(check())


def test_dispatch_rejects_nonexistent_tenant(journal_store):
    async def check():
        with pytest.raises(IntegrityError):
            await ResolveJournal(journal_store).dispatch("00000000-0000-4000-8000-000000000099", "op_1", "a" * 64)

    asyncio.run(check())


def test_tenant_deletion_cascades_to_attempt(journal_store):
    async def setup():
        assert await ResolveJournal(journal_store).dispatch(TENANT_A, "op_1", "a" * 64)

    asyncio.run(setup())
    with journal_store() as db:
        db.delete(db.get(Tenant, uuid.UUID(TENANT_A)))
        db.commit()
        assert db.scalar(select(ResolveAttempt)) is None


def test_terminal_transition_is_tenant_scoped_and_not_repeatable(journal_store):
    async def check():
        journal = ResolveJournal(journal_store)
        assert await journal.dispatch(TENANT_A, "op_1", "a" * 64)
        with pytest.raises(ResolveJournalError):
            await journal.applied(TENANT_B, "op_1", "foreign")
        await journal.applied(TENANT_A, "op_1", "timeline_1")
        with pytest.raises(ResolveJournalError):
            await journal.unknown(TENANT_A, "op_1")
        assert not await journal.dispatch(TENANT_A, "op_1", "a" * 64)

    asyncio.run(check())


def test_competing_terminal_writes_have_only_one_winner(journal_store):
    async def check():
        first, second = ResolveJournal(journal_store), ResolveJournal(journal_store)
        assert await first.dispatch(TENANT_A, "op_1", "a" * 64)
        outcomes = await asyncio.gather(
            first.applied(TENANT_A, "op_1", "timeline_1"),
            second.unknown(TENANT_A, "op_1"),
            return_exceptions=True,
        )
        assert sum(result is None for result in outcomes) == 1
        assert sum(isinstance(result, ResolveJournalError) for result in outcomes) == 1
        stored = await first.get(TENANT_A, "op_1")
        assert (stored.status, stored.timeline_id) in (("applied", "timeline_1"), ("unknown", None))
        assert not await second.dispatch(TENANT_A, "op_1", "a" * 64)

    asyncio.run(check())


def test_readback_is_tenant_scoped_and_survives_journal_restart(journal_store):
    async def check():
        first = ResolveJournal(journal_store)
        assert await first.dispatch(TENANT_A, "op_1", "a" * 64)
        assert await first.get(TENANT_B, "op_1") is None
        await first.unknown(TENANT_A, "op_1")
        snapshot = await ResolveJournal(journal_store).get(TENANT_A, "op_1")
        assert snapshot.operation_id == "op_1"
        assert snapshot.fingerprint == "a" * 64
        assert snapshot.status == "unknown" and snapshot.timeline_id is None

    asyncio.run(check())


def test_recovery_intent_persists_with_tenant_scoped_attempt(journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1", "clip_2"))
        journal = ResolveJournal(journal_store)
        assert await journal.dispatch(TENANT_A, "op_1", plan.fingerprint(), recovery_intent=plan.recovery_record())
        assert await journal.get(TENANT_B, "op_1") is None
        snapshot = await ResolveJournal(journal_store).get(TENANT_A, "op_1")
        assert snapshot.validated_recovery_plan() == plan
        assert snapshot.status == "dispatched"

    asyncio.run(check())


def test_recovery_validation_rejects_intent_from_another_attempt(journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        other = CreateTimelinePlan("project_b", "Cut", ("clip_1",))
        journal = ResolveJournal(journal_store)
        assert await journal.dispatch(TENANT_A, "op_1", plan.fingerprint(), recovery_intent=plan.recovery_record())
        with journal_store() as db:
            db.execute(update(ResolveAttempt).values(recovery_intent=other.recovery_record()))
            db.commit()
        snapshot = await journal.get(TENANT_A, "op_1")
        assert snapshot.status == "dispatched"
        with pytest.raises(ResolveJournalError, match="does not match"):
            snapshot.validated_recovery_plan()

    asyncio.run(check())


def test_recovery_intent_must_match_dispatch_fingerprint(journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        journal = ResolveJournal(journal_store)
        with pytest.raises(ValueError, match="does not match"):
            await journal.dispatch(TENANT_A, "op_1", "a" * 64, recovery_intent=plan.recovery_record())
        assert await journal.get(TENANT_A, "op_1") is None

    asyncio.run(check())


def test_unresolved_listing_is_tenant_scoped_and_paged(journal_store):
    async def check():
        journal = ResolveJournal(journal_store)
        for tenant, operation in (
            (TENANT_A, "first"),
            (TENANT_B, "private"),
            (TENANT_A, "finished"),
            (TENANT_A, "uncertain"),
        ):
            assert await journal.dispatch(tenant, operation, "a" * 64)
        await journal.applied(TENANT_A, "finished", "timeline")
        await journal.unknown(TENANT_A, "uncertain")
        first = await journal.list_unresolved(TENANT_A, limit=1)
        second = await journal.list_unresolved(TENANT_A, after=first[0].cursor, limit=1)
        assert [(item.attempt.operation_id, item.attempt.status) for item in first + second] == [
            ("first", "dispatched"),
            ("uncertain", "unknown"),
        ]
        assert await journal.list_unresolved(TENANT_A, after=second[0].cursor) == ()
        assert [item.attempt.operation_id for item in await journal.list_unresolved(TENANT_B)] == ["private"]

    asyncio.run(check())


@pytest.mark.parametrize("options", [{"limit": 0}, {"limit": 101}, {"limit": True}, {"after": -1}, {"after": True}])
def test_unresolved_listing_rejects_invalid_pagination(journal_store, options):
    async def check():
        with pytest.raises(ValueError):
            await ResolveJournal(journal_store).list_unresolved(TENANT_A, **options)

    asyncio.run(check())


@pytest.mark.parametrize(
    "values",
    [
        {"status": "finished"},
        {"status": "applied", "timeline_id": None},
        {"status": "unknown", "timeline_id": "unexpected"},
        {"fingerprint": "short"},
    ],
)
def test_database_rejects_invalid_attempt_state(journal_store, values):
    async def setup():
        assert await ResolveJournal(journal_store).dispatch(TENANT_A, "op_1", "a" * 64)

    asyncio.run(setup())
    with journal_store() as db:
        with pytest.raises(IntegrityError):
            db.execute(update(ResolveAttempt).values(**values))
            db.commit()
        db.rollback()


def test_remote_failure_records_unknown_and_rejects_repeat(tmp_path, journal_store):
    async def check():
        plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
        adapter = SimpleNamespace(
            get_current_project=AsyncMock(return_value={"id": "project_a", "name": "A"}),
            _create_timeline=AsyncMock(side_effect=ConnectionError("lost")),
        )
        auth = SimpleNamespace(authorize=AsyncMock(return_value=True))
        executor = TimelineExecutor(
            adapter, auth, ResolveJournal(journal_store), tmp_path / "resolve.lock", allow_experimental_mutation=True
        )
        with pytest.raises(ResolveOutcomeUnknown):
            await executor.create(TENANT_A, "op_1", plan)
        with journal_store() as db:
            attempt = db.scalar(select(ResolveAttempt).where(ResolveAttempt.operation_id == "op_1"))
            assert attempt.status == "unknown"
        with pytest.raises(ResolveMCPError, match="already dispatched"):
            await executor.create(TENANT_A, "op_1", plan)
        adapter._create_timeline.assert_awaited_once()

    asyncio.run(check())
