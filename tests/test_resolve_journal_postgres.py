"""Opt-in test against a dedicated, already migrated PostgreSQL test database."""

import asyncio
import os
import uuid

import pytest
from sqlalchemy import create_engine, inspect, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from video_studio.db import Job, JobStatus, Tenant
from video_studio.resolve_journal import ResolveAttempt, ResolveJobTimelineJournal, ResolveJournal, ResolveJournalError
from video_studio.resolve_timeline_plan import CreateTimelinePlan


@pytest.mark.db
def test_postgres_journal_is_tenant_scoped_and_rejects_duplicate_dispatch():
    raw_url = os.environ.get("RESOLVE_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("Set RESOLVE_TEST_POSTGRES_URL to an isolated migrated resolve_ledger_test database")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql" or url.database not in {"resolve_ledger_test", "resolve_ledger_job_test"}:
        pytest.fail("Resolve journal test requires a dedicated Resolve ledger test PostgreSQL database")
    engine = create_engine(url)
    try:
        assert inspect(engine).has_table("resolve_mutation_attempts")
        factory = sessionmaker(engine)
        tenant_a, tenant_b, job_id, foreign_job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with factory() as db:
            db.add_all([Tenant(id=tenant_a, name="resolve-test-a"), Tenant(id=tenant_b, name="resolve-test-b")])
            db.commit()
            db.add_all(
                [
                    Job(id=job_id, tenant_id=tenant_a, topic="resolve test", status=JobStatus.RUNNING),
                    Job(id=foreign_job, tenant_id=tenant_b, topic="resolve test", status=JobStatus.RUNNING),
                ]
            )
            db.commit()

        async def check():
            first, second = ResolveJournal(factory), ResolveJournal(factory)
            t1, t2 = str(tenant_a), str(tenant_b)
            results = await asyncio.gather(first.dispatch(t1, "op_1", "a" * 64), second.dispatch(t1, "op_1", "a" * 64))
            assert sorted(results) == [False, True]
            assert await first.get(t2, "op_1") is None
            with pytest.raises(ResolveJournalError):
                await first.applied(t2, "op_1", "foreign")
            await first.unknown(t1, "op_1")
            assert (await second.get(t1, "op_1")).status == "unknown"
            assert not await second.dispatch(t1, "op_1", "a" * 64)
            assert await first.dispatch(t1, "op_2", "b" * 64)
            outcomes = await asyncio.gather(
                first.applied(t1, "op_2", "timeline_1"), second.unknown(t1, "op_2"), return_exceptions=True
            )
            assert sum(result is None for result in outcomes) == 1
            assert sum(isinstance(result, ResolveJournalError) for result in outcomes) == 1
            result = await second.get(t1, "op_2")
            assert (result.status, result.timeline_id) in (("applied", "timeline_1"), ("unknown", None))
            plan = CreateTimelinePlan("project_a", "Cut", ("clip_1",))
            assert await first.dispatch(t1, "op_3", plan.fingerprint(), recovery_intent=plan.recovery_record())
            assert await second.get(t2, "op_3") is None
            stored = await second.get(t1, "op_3")
            assert stored.validated_recovery_plan() == plan
            with pytest.raises(ResolveJournalError):
                await first.dispatch_for_job(t2, str(job_id), "op_4", plan)
            job_results = await asyncio.gather(
                first.dispatch_for_job(t1, str(job_id), "op_4", plan),
                second.dispatch_for_job(t1, str(job_id), "op_4", plan),
            )
            assert sorted(job_results) == [False, True]
            assert (await first.get(t1, "op_4")).job_id == job_id
            bound = ResolveJobTimelineJournal(first, t1, str(job_id))
            assert await bound.dispatch(t1, "op_5", plan.fingerprint(), recovery_intent=plan.recovery_record())
            with pytest.raises(ResolveJournalError):
                await bound.applied(t2, "op_5", "foreign")
            await bound.applied(t1, "op_5", "timeline_2")
            assert (await second.get(t1, "op_5")).timeline_id == "timeline_2"
            assert await first.dispatch_for_job(t1, str(job_id), "op_6", plan)
            with factory() as db:
                db.execute(
                    update(ResolveAttempt)
                    .where(ResolveAttempt.tenant_id == tenant_a, ResolveAttempt.operation_id == "op_6")
                    .values(job_id=foreign_job)
                )
                db.commit()
            corrupted = ResolveJobTimelineJournal(first, t1, str(foreign_job))
            with pytest.raises(ResolveJournalError):
                await corrupted.unknown(t1, "op_6")

        asyncio.run(check())
    finally:
        engine.dispose()
