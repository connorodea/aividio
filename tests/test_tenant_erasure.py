"""Offline SQLite + moto S3 tests for FK-safe tenant data erasure and GDPR receipts."""

from __future__ import annotations

import dataclasses
import hashlib
import uuid
from pathlib import Path

import boto3
import pytest
from botocore.config import Config
from moto import mock_aws
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.schema import CreateTable

from video_studio import db as db_mod
from video_studio.objectstore import S3ObjectStore, object_key, upload_key
from video_studio.resolve_journal import ResolveAttempt
from video_studio.tenant_erasure import (
    ActiveWorkConflictError,
    ErasureAuditStore,
    ErasureReceipt,
    TenantErasureError,
    TenantNotFoundError,
    compute_tenant_id_sha256,
    execute_tenant_erasure,
    plan_tenant_erasure,
    verify_erasure_receipt,
)

TEST_BUCKET = "filmfusion-erasure-test-bucket"
FAKE_AWS_CREDS = {"aws_access_key_id": "testing", "aws_secret_access_key": "testing"}
SIGNING_SECRET = "operator-erasure-hmac-signing-key-test-only"


@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(_type, _compiler, **_kw) -> str:
    return "JSON"


def _postgres_ddl_snapshot() -> tuple[str, ...]:
    dialect = postgresql.dialect()
    return tuple(str(CreateTable(table).compile(dialect=dialect)) for table in db_mod.Base.metadata.sorted_tables)


_PG_DDL_AT_IMPORT = _postgres_ddl_snapshot()


@pytest.fixture()
def sqlite_session(tmp_path: Path):
    db_file = tmp_path / "erasure_test.sqlite3"
    engine = create_engine(f"sqlite:///{db_file}")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    db_mod.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        yield session
    engine.dispose()


@pytest.fixture()
def s3_env():
    with mock_aws():
        client = boto3.client(
            "s3",
            region_name="us-east-1",
            config=Config(signature_version="s3v4"),
            **FAKE_AWS_CREDS,
        )
        store = S3ObjectStore(bucket=TEST_BUCKET, client=client)
        store.ensure_bucket()
        yield store, client


def _seed_tenant_everywhere(
    session: Session,
    *,
    data_dir: Path,
    s3_store: S3ObjectStore,
    label: str,
    outside_canary: Path | None = None,
) -> dict[str, uuid.UUID]:
    """Seed one tenant across all 44 tenant-linked ORM tables, local disk, and S3."""
    tenant = db_mod.Tenant(name=f"Tenant {label}", plan="pro", stripe_customer_id=f"cus_{label}")
    session.add(tenant)
    session.flush()

    session.add(
        db_mod.StripeSubscription(
            tenant_id=tenant.id,
            id=f"sub_{label}",
            last_event_created=100,
            terminal=False,
        )
    )
    session.add(
        db_mod.ApiKey(
            tenant_id=tenant.id,
            key_hash=hashlib.sha256(f"raw-key-{label}".encode()).hexdigest(),
        )
    )
    session.add(db_mod.LlmCall(tenant_id=tenant.id, kind="script"))

    batch = db_mod.Batch(tenant_id=tenant.id, name=f"batch-{label}", template="bold")
    upload = db_mod.Upload(
        tenant_id=tenant.id,
        filename=f"{label}.mp4",
        content_type="video/mp4",
        size_bytes=2048,
        received_bytes=2048,
        status=db_mod.UploadStatus.READY,
    )
    font = db_mod.CaptionFont(
        tenant_id=tenant.id,
        name=f"font-{label}",
        filename="brand.ttf",
        format="ttf",
        family="Sans",
        size_bytes=512,
        sha256="a" * 64,
        license_attestation="licensed",
    )
    profile = db_mod.ChannelProfile(
        tenant_id=tenant.id,
        slug=f"channel-{label}",
        name=f"Channel {label}",
        version=1,
    )
    session.add_all([batch, upload, font, profile])
    session.flush()

    session.add(db_mod.ChannelProfileVersion(profile_id=profile.id, version=1, config={"niche": "tech"}))
    session.add(db_mod.Preset(tenant_id=tenant.id, kind="brand_kit", name=f"kit-{label}", config={"c": "#000"}))
    session.add(db_mod.WebhookSecret(tenant_id=tenant.id, sealed="v1:sealed-hook"))
    session.add(
        db_mod.VoiceboxConnection(
            tenant_id=tenant.id,
            base_url="https://voice.example.invalid",
            token_sealed="v1:sealed-vb",
        )
    )
    session.add(
        db_mod.PlatformConnection(
            tenant_id=tenant.id,
            platform="youtube",
            token_sealed="v1:sealed-yt",
        )
    )

    parent_job = db_mod.Job(
        tenant_id=tenant.id,
        idempotency_key=f"parent-{label}",
        topic=f"Parent topic {label}",
        template="bold",
        kind="video",
        batch_id=batch.id,
        source_upload_id=upload.id,
        channel_profile_id=profile.id,
        status=db_mod.JobStatus.SUCCEEDED,
    )
    session.add(parent_job)
    session.flush()

    child_job = db_mod.Job(
        tenant_id=tenant.id,
        idempotency_key=f"child-{label}",
        topic=f"Child topic {label}",
        template="bold",
        kind="video",
        source_job_id=parent_job.id,
        channel_profile_id=profile.id,
        status=db_mod.JobStatus.SUCCEEDED,
    )
    session.add(child_job)
    session.flush()

    session.add(
        db_mod.Draft(
            tenant_id=tenant.id,
            topic="draft topic",
            title=f"Draft {label}",
            script="Hello world",
            provider="openai",
            job_id=parent_job.id,
        )
    )
    session.add(
        db_mod.WebhookDelivery(
            tenant_id=tenant.id,
            job_id=parent_job.id,
            url="https://example.invalid/webhook",
            status="delivered",
            attempts=1,
        )
    )

    exp = db_mod.Experiment(tenant_id=tenant.id, topic=f"Exp {label}")
    session.add(exp)
    session.flush()
    session.add(
        db_mod.ExperimentVariant(
            experiment_id=exp.id,
            key="A",
            template="bold",
            job_id=parent_job.id,
        )
    )
    session.add(
        db_mod.ExperimentObservation(
            experiment_id=exp.id,
            variant="A",
            impressions=200,
            views=80,
            watch_seconds=310.0,
            likes=15,
        )
    )

    session.add(
        db_mod.Publication(
            tenant_id=tenant.id,
            channel_profile_id=profile.id,
            job_id=parent_job.id,
            state=db_mod.PublicationState.DRAFT,
            artifact_path="output.mp4",
            artifact_sha256="b" * 64,
            meta={"title": f"Video {label}"},
        )
    )
    session.add(
        ResolveAttempt(
            tenant_id=tenant.id,
            operation_id=f"resolve-op-{label}",
            fingerprint="c" * 64,
            status="dispatched",
            timeline_id=None,
            recovery_intent={"op": "create"},
            job_id=parent_job.id,
        )
    )

    conv = db_mod.AgentConversation(tenant_id=tenant.id, title=f"Chat {label}")
    session.add(conv)
    session.flush()
    session.add(
        db_mod.AgentMessage(
            conversation_id=conv.id,
            seq=1,
            role="user",
            content=[{"type": "text", "text": f"hello from {label}"}],
        )
    )
    run1 = db_mod.AgentRun(
        conversation_id=conv.id,
        tenant_id=tenant.id,
        status="succeeded",
        model="claude-sonnet",
        tool_calls=1,
    )
    run2 = db_mod.AgentRun(
        conversation_id=conv.id,
        tenant_id=tenant.id,
        status="succeeded",
        model="claude-sonnet",
        tool_calls=0,
    )
    session.add_all([run1, run2])
    session.flush()

    session.add(
        db_mod.AgentEvent(
            conversation_id=conv.id,
            tenant_id=tenant.id,
            run_id=run1.id,
            seq=1,
            kind="message",
            data={"ok": True},
        )
    )
    session.add(
        db_mod.AgentAction(
            conversation_id=conv.id,
            run_id=run1.id,
            tenant_id=tenant.id,
            tool="create_job",
            outcome="ok",
            status_code=201,
            job_id=parent_job.id,
        )
    )
    session.add(
        db_mod.AgentOutcome(
            tenant_id=tenant.id,
            conversation_id=conv.id,
            run_id=run1.id,
            job_id=parent_job.id,
            revision_run_id=run2.id,
            brief={"goal": "retention"},
            status="passed",
            revisions=1,
            max_revisions=2,
            passes=[{"pass": 1}],
        )
    )
    session.add(
        db_mod.AgentNote(
            tenant_id=tenant.id,
            text=f"confidential preference {label}",
            source="user",
            run_id=run1.id,
        )
    )
    ledger = db_mod.AgentLedgerEntry(
        tenant_id=tenant.id,
        run_id=run1.id,
        state="settled",
        model="claude-sonnet",
        price_version="2026-01",
        reserved_micros=45000,
        actual_micros=39500,
        input_tokens=800,
        output_tokens=320,
        note=f"tenant-pii-note-{label}",
    )
    session.add(ledger)

    sched = db_mod.AgentSchedule(
        tenant_id=tenant.id,
        name=f"sched-{label}",
        prompt="daily digest",
        cron="0 9 * * *",
        time_zone="UTC",
        missed_policy="skip",
        mode="cron",
        status="paused",
    )
    session.add(sched)
    session.flush()
    session.add(
        db_mod.AgentOccurrence(
            schedule_id=sched.id,
            tenant_id=tenant.id,
            scheduled_for=db_mod.utcnow(),
            status="succeeded",
            conversation_id=conv.id,
            run_id=run1.id,
        )
    )
    session.add(
        db_mod.AgentAlert(
            tenant_id=tenant.id,
            schedule_id=sched.id,
            schedule_name=sched.name,
            reason="paused by owner",
        )
    )

    proj = db_mod.StudioProject(
        tenant_id=tenant.id,
        name=f"Project {label}",
        folder="/",
        kind="media",
        upload_id=upload.id,
        source_job_id=parent_job.id,
    )
    session.add(proj)
    session.flush()
    session.add(
        db_mod.StudioEdit(
            project_id=proj.id,
            tenant_id=tenant.id,
            seq=1,
            label="trim intro",
            actor="api",
            ops=[{"op": "delete_words", "start": 0, "end": 1}],
            edl_after={"segments": []},
            diff={"removed": 1},
        )
    )
    session.add(
        db_mod.StudioUsage(
            tenant_id=tenant.id,
            kind="transcribe",
            quantity=2.5,
            unit="minutes",
            job_id=parent_job.id,
            project_id=proj.id,
        )
    )

    # Commissioning RESTRICT chain
    snap = db_mod.CommissioningEvidenceSnapshot(
        tenant_id=tenant.id,
        channel_profile_id=profile.id,
        source_kind="fixture",
        freshness_status="synthetic",
        content_hash="d" * 64,
    )
    session.add(snap)
    session.flush()
    session.add(
        db_mod.CommissioningEvidenceItem(
            tenant_id=tenant.id,
            snapshot_id=snap.id,
            external_key=f"ev-{label}",
            topic_key="topic-alpha",
            classification="opportunity",
            kind="metric",
            source="analytics",
            summary="strong retention",
            metric={"retention": 0.78},
            content_hash="e" * 64,
        )
    )
    crun = db_mod.CommissioningRun(
        tenant_id=tenant.id,
        channel_profile_id=profile.id,
        profile_version=1,
        profile_content_hash="f" * 64,
        snapshot_id=snap.id,
        requested_count=1,
        produced_count=1,
        planner_mode="deterministic",
    )
    session.add(crun)
    session.flush()
    comm = db_mod.Commission(
        tenant_id=tenant.id,
        run_id=crun.id,
        channel_profile_id=profile.id,
        profile_version=1,
        topic_key="topic-alpha",
        status="approved",
        current_revision=1,
    )
    session.add(comm)
    session.flush()
    session.add(
        db_mod.CommissionRevision(
            tenant_id=tenant.id,
            commission_id=comm.id,
            revision=1,
            status="approved",
            payload={"hook": "Why checkpoints matter"},
            content_hash="1" * 64,
        )
    )
    cdec = db_mod.CommissionDecision(
        tenant_id=tenant.id,
        commission_id=comm.id,
        revision=1,
        content_hash="1" * 64,
        decision="approve",
        actor="editor",
        notes="ship it",
    )
    session.add(cdec)
    session.flush()
    cbrief = db_mod.CommissionBrief(
        tenant_id=tenant.id,
        commission_id=comm.id,
        revision=1,
        revision_hash="1" * 64,
        decision_id=cdec.id,
        payload={"publication_authorized": False},
        brief_hash="2" * 64,
    )
    session.add(cbrief)
    session.flush()
    creceipt = db_mod.CommissionReceipt(
        tenant_id=tenant.id,
        commission_id=comm.id,
        brief_id=cbrief.id,
        brief_hash="2" * 64,
        producer="video_job",
        status="accepted",
        payload={"job_id": str(parent_job.id)},
    )
    session.add(creceipt)
    session.flush()
    session.add(
        db_mod.CommissionHandoffAttempt(
            tenant_id=tenant.id,
            idempotency_key=f"handoff-{label}",
            commission_id=comm.id,
            brief_id=cbrief.id,
            brief_hash="2" * 64,
            producer="video_job",
            status="succeeded",
            receipt_id=creceipt.id,
        )
    )
    session.commit()

    # Local filesystem artifacts under <data_dir>/tenants/<tenant_id>/...
    t_dir = data_dir / "tenants" / str(tenant.id)
    job_local_dir = t_dir / "jobs" / str(parent_job.id)
    job_local_dir.mkdir(parents=True, exist_ok=True)
    mp4_local = job_local_dir / "output.mp4"
    srt_local = job_local_dir / "captions.srt"
    mp4_local.write_bytes(f"mp4-bytes-{label}".encode())
    srt_local.write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{label}\n")
    asset_local = t_dir / "assets" / "broll.mp4"
    asset_local.parent.mkdir(parents=True, exist_ok=True)
    asset_local.write_bytes(f"broll-{label}".encode())

    if outside_canary is not None:
        (t_dir / "jobs" / "escape_link.txt").symlink_to(outside_canary)

    # Remote S3 objects under tenants/<tenant_id>/...
    s3_store.put_file(object_key(tenant.id, parent_job.id, "output.mp4"), mp4_local, "video/mp4")
    s3_store.put_file(object_key(tenant.id, parent_job.id, "captions.srt"), srt_local, "application/x-subrip")
    s3_store.put_file(upload_key(tenant.id, upload.id), asset_local, "video/mp4")

    return {
        "tenant_id": tenant.id,
        "parent_job_id": parent_job.id,
        "child_job_id": child_job.id,
        "upload_id": upload.id,
        "schedule_id": sched.id,
        "ledger_id": ledger.id,
    }


def _total_rows_across_all_tables(session: Session) -> dict[str, int]:
    return {
        table.name: int(session.scalar(select(func.count()).select_from(table)) or 0)
        for table in db_mod.Base.metadata.sorted_tables
    }


def test_postgres_ddl_remains_completely_unmodified():
    assert _postgres_ddl_snapshot() == _PG_DDL_AT_IMPORT
    assert len(db_mod.Base.metadata.tables) == 45


def test_dry_run_inventory_and_full_erasure_preserves_other_tenants_and_ledger_micros(
    sqlite_session: Session,
    s3_env,
    tmp_path: Path,
):
    s3_store, s3_client = s3_env
    data_dir = tmp_path / "data"
    outside_canary = tmp_path / "outside_canary_do_not_delete.txt"
    outside_canary.write_text("CRITICAL_HOST_CANARY_PAYLOAD")

    # Global Stripe webhook deduplication event (non-tenant table)
    sqlite_session.add(db_mod.StripeEvent(id="evt_global_001"))
    sqlite_session.commit()

    alpha = _seed_tenant_everywhere(
        sqlite_session,
        data_dir=data_dir,
        s3_store=s3_store,
        label="alpha",
        outside_canary=outside_canary,
    )
    bravo = _seed_tenant_everywhere(
        sqlite_session,
        data_dir=data_dir,
        s3_store=s3_store,
        label="bravo",
        outside_canary=None,
    )

    counts_before_plan = _total_rows_across_all_tables(sqlite_session)
    s3_keys_before = {obj["Key"] for obj in s3_client.list_objects_v2(Bucket=TEST_BUCKET).get("Contents", [])}
    assert len(s3_keys_before) == 6

    # 1. Dry-run plan mutates ZERO DB rows, ZERO S3 keys, and ZERO local files
    plan = plan_tenant_erasure(
        sqlite_session,
        alpha["tenant_id"],
        data_dir=data_dir,
        ledger_policy="anonymize",
    )
    assert plan.tenant_id == str(alpha["tenant_id"])
    assert plan.active_jobs == 0
    assert plan.active_schedules == 0
    assert plan.ledger_rows_to_anonymize == 1
    assert plan.table_counts["tenants"] == 1
    assert plan.table_counts["jobs"] == 2
    assert plan.table_counts["agent_runs"] == 2
    assert plan.table_counts["agent_messages"] == 1
    assert plan.table_counts["channel_profile_versions"] == 1
    assert plan.table_counts["experiment_variants"] == 1
    assert plan.table_counts["experiment_observations"] == 1
    assert plan.table_counts["commission_handoff_attempts"] == 1
    assert plan.table_counts["commission_receipts"] == 1
    assert plan.table_counts["commission_briefs"] == 1
    assert plan.table_counts["publications"] == 1
    assert plan.table_counts["resolve_mutation_attempts"] == 1
    # 3 regular files + 1 internal symlink entry counted for unlink, 0 bytes read from symlink target
    assert plan.local_files == 4
    expected_alpha_bytes = (
        len(b"mp4-bytes-alpha") + len(b"1\n00:00:00,000 --> 00:00:01,000\nalpha\n") + len(b"broll-alpha")
    )
    assert plan.local_bytes == expected_alpha_bytes
    assert _total_rows_across_all_tables(sqlite_session) == counts_before_plan
    assert {obj["Key"] for obj in s3_client.list_objects_v2(Bucket=TEST_BUCKET).get("Contents", [])} == s3_keys_before
    assert (data_dir / "tenants" / str(alpha["tenant_id"])).exists()

    # 2. Execute full tenant erasure for Tenant Alpha (ledger_policy="anonymize")
    audit_store = ErasureAuditStore(tmp_path / "audit")
    receipt = execute_tenant_erasure(
        sqlite_session,
        alpha["tenant_id"],
        signing_secret=SIGNING_SECRET,
        data_dir=data_dir,
        object_store=s3_store,
        ledger_policy="anonymize",
        audit_store=audit_store,
    )

    # 3. Verify GDPR receipt HMAC signature, non-PII hashing, and tamper detection
    assert verify_erasure_receipt(receipt, SIGNING_SECRET) is True
    assert verify_erasure_receipt(receipt, "wrong-secret") is False
    assert verify_erasure_receipt(receipt, "") is False
    assert receipt.tenant_id_sha256 == compute_tenant_id_sha256(alpha["tenant_id"])
    assert str(alpha["tenant_id"]) not in str(receipt.to_dict())
    assert receipt.s3_objects_deleted == 3
    assert receipt.local_files_deleted == 4
    assert receipt.local_bytes_deleted == expected_alpha_bytes
    assert receipt.ledger_rows_anonymized == 1

    tampered = dataclasses.replace(receipt, s3_objects_deleted=2)
    assert verify_erasure_receipt(tampered, SIGNING_SECRET) is False

    stored_receipt = audit_store.get_receipt(receipt.receipt_id, tenant_id=alpha["tenant_id"])
    assert stored_receipt == receipt
    assert ErasureReceipt.from_dict(receipt.to_dict()) == receipt
    assert audit_store.find_receipts_for_tenant(alpha["tenant_id"]) == [receipt]
    assert audit_store.find_receipts_for_tenant(bravo["tenant_id"]) == []
    with pytest.raises(TenantNotFoundError) as exc_wrong_tenant_receipt:
        audit_store.get_receipt(receipt.receipt_id, tenant_id=bravo["tenant_id"])
    assert exc_wrong_tenant_receipt.value.status_code == 404
    with pytest.raises(TenantNotFoundError) as exc_unknown_receipt:
        audit_store.get_receipt(uuid.uuid4())
    assert exc_unknown_receipt.value.status_code == 404

    # 4. External symlink target canary is 100% intact, while Tenant Alpha's dir is gone
    assert outside_canary.exists()
    assert outside_canary.read_text() == "CRITICAL_HOST_CANARY_PAYLOAD"
    assert not (data_dir / "tenants" / str(alpha["tenant_id"])).exists()
    assert (data_dir / "tenants" / str(bravo["tenant_id"])).exists()

    # 5. Tenant Alpha's S3 objects are 100% gone; Tenant Bravo's 3 S3 objects remain intact
    remaining_s3_keys = {obj["Key"] for obj in s3_client.list_objects_v2(Bucket=TEST_BUCKET).get("Contents", [])}
    assert len(remaining_s3_keys) == 3
    assert all(key.startswith(f"tenants/{bravo['tenant_id']}/") for key in remaining_s3_keys)

    # 6. Tenant Alpha's AgentLedgerEntry is anonymized with exact USD microdollars preserved!
    alpha_ledger = sqlite_session.get(db_mod.AgentLedgerEntry, alpha["ledger_id"])
    assert alpha_ledger is not None
    assert alpha_ledger.tenant_id is None
    assert alpha_ledger.run_id is None
    assert alpha_ledger.note is None
    assert alpha_ledger.reserved_micros == 45000
    assert alpha_ledger.actual_micros == 39500

    # 7. Every single other table has ONLY Tenant Bravo's rows (exact half of initial counts) + global StripeEvent!
    counts_after = _total_rows_across_all_tables(sqlite_session)
    assert counts_after["stripe_events"] == 1
    assert counts_after["agent_ledger"] == 2  # 1 anonymized + 1 Bravo
    for table_name, before_cnt in counts_before_plan.items():
        if table_name in ("stripe_events", "agent_ledger"):
            continue
        assert counts_after[table_name] == before_cnt // 2, f"unexpected row count in {table_name}"

    # 8. Re-running on already-erased Tenant Alpha or unknown UUID -> strict 404 TenantNotFoundError
    for missing_id in (alpha["tenant_id"], uuid.uuid4()):
        with pytest.raises(TenantNotFoundError) as exc_plan_404:
            plan_tenant_erasure(sqlite_session, missing_id)
        assert exc_plan_404.value.status_code == 404

        with pytest.raises(TenantNotFoundError) as exc_exec_404:
            execute_tenant_erasure(sqlite_session, missing_id, signing_secret=SIGNING_SECRET)
        assert exc_exec_404.value.status_code == 404

    # Post-run PostgreSQL DDL check
    assert _postgres_ddl_snapshot() == _PG_DDL_AT_IMPORT


def test_active_work_blocks_with_409_until_force_cancel_and_purge_policy_deletes_ledger(
    sqlite_session: Session,
    s3_env,
    tmp_path: Path,
):
    s3_store, _ = s3_env
    data_dir = tmp_path / "data"
    seeded = _seed_tenant_everywhere(
        sqlite_session,
        data_dir=data_dir,
        s3_store=s3_store,
        label="active-tenant",
    )

    # Mark one job RUNNING and one schedule active
    job = sqlite_session.get(db_mod.Job, seeded["parent_job_id"])
    sched = sqlite_session.get(db_mod.AgentSchedule, seeded["schedule_id"])
    assert job is not None and sched is not None
    job.status = db_mod.JobStatus.RUNNING
    sched.status = "active"
    sqlite_session.commit()

    plan = plan_tenant_erasure(sqlite_session, seeded["tenant_id"], data_dir=data_dir, ledger_policy="purge")
    assert plan.active_jobs == 1
    assert plan.active_schedules == 1

    # Refuses with 409 ActiveWorkConflictError before touching DB, disk, or S3
    with pytest.raises(ActiveWorkConflictError) as exc_409:
        execute_tenant_erasure(
            sqlite_session,
            seeded["tenant_id"],
            signing_secret=SIGNING_SECRET,
            data_dir=data_dir,
            object_store=s3_store,
            force_cancel_active=False,
        )
    assert exc_409.value.status_code == 409
    assert (data_dir / "tenants" / str(seeded["tenant_id"])).exists()
    assert s3_store.exists(object_key(seeded["tenant_id"], seeded["parent_job_id"], "output.mp4"))

    # With force_cancel_active=True and ledger_policy="purge", fences active work and deletes ledger too
    receipt = execute_tenant_erasure(
        sqlite_session,
        seeded["tenant_id"],
        signing_secret=SIGNING_SECRET,
        data_dir=data_dir,
        object_store=s3_store,
        force_cancel_active=True,
        ledger_policy="purge",
    )
    assert verify_erasure_receipt(receipt, SIGNING_SECRET) is True
    assert receipt.ledger_policy == "purge"
    assert receipt.ledger_rows_anonymized == 0
    assert receipt.table_counts["agent_ledger"] == 1
    assert sqlite_session.get(db_mod.AgentLedgerEntry, seeded["ledger_id"]) is None
    assert sqlite_session.get(db_mod.Tenant, seeded["tenant_id"]) is None


def test_symlinked_tenants_root_or_tenant_root_rejected_with_422(sqlite_session: Session, tmp_path: Path):
    tenant = db_mod.Tenant(name="SymCheck", plan="free")
    sqlite_session.add(tenant)
    sqlite_session.commit()

    outside_dir = tmp_path / "outside_protected"
    outside_dir.mkdir()
    canary = outside_dir / "keep.txt"
    canary.write_text("keep")

    bad_data_dir = tmp_path / "bad_data"
    bad_data_dir.mkdir()
    (bad_data_dir / "tenants").symlink_to(outside_dir)

    with pytest.raises(TenantErasureError) as exc_422:
        execute_tenant_erasure(
            sqlite_session,
            tenant.id,
            signing_secret=SIGNING_SECRET,
            data_dir=bad_data_dir,
        )
    assert exc_422.value.status_code == 422
    assert canary.read_text() == "keep"
    # Tenant DB row was NOT deleted because pre-flight path validation caught the symlink first
    assert sqlite_session.get(db_mod.Tenant, tenant.id) is not None

    # Symlinked <data_dir>/tenants/<tenant_id> is also rejected before DB mutation
    sym_tenant_root = tmp_path / "sym_tenant_data"
    (sym_tenant_root / "tenants").mkdir(parents=True)
    (sym_tenant_root / "tenants" / str(tenant.id)).symlink_to(outside_dir)
    with pytest.raises(TenantErasureError) as exc_tdir:
        execute_tenant_erasure(
            sqlite_session,
            tenant.id,
            signing_secret=SIGNING_SECRET,
            data_dir=sym_tenant_root,
        )
    assert exc_tdir.value.status_code == 422
    assert canary.read_text() == "keep"
    assert sqlite_session.get(db_mod.Tenant, tenant.id) is not None

    # Empty signing_secret, invalid policy, and malformed UUIDs raise 422
    with pytest.raises(TenantErasureError) as exc_sec:
        execute_tenant_erasure(sqlite_session, tenant.id, signing_secret="   ")
    assert exc_sec.value.status_code == 422

    with pytest.raises(TenantErasureError) as exc_pol:
        plan_tenant_erasure(sqlite_session, tenant.id, ledger_policy="keep_forever")  # type: ignore[arg-type]
    assert exc_pol.value.status_code == 422

    with pytest.raises(TenantErasureError) as exc_uuid:
        plan_tenant_erasure(sqlite_session, "not-a-valid-uuid")
    assert exc_uuid.value.status_code == 422


def test_audit_store_wal_persistence_and_zero_raw_tenant_id_on_disk(sqlite_session: Session, tmp_path: Path):
    tenant = db_mod.Tenant(name="AuditWalTenant", plan="pro")
    sqlite_session.add(tenant)
    sqlite_session.commit()
    tenant_uuid = tenant.id

    audit_file = tmp_path / "compliance" / "gdpr_receipts.sqlite3"
    store_writer = ErasureAuditStore(audit_file)
    receipt = execute_tenant_erasure(
        sqlite_session,
        tenant_uuid,
        signing_secret=SIGNING_SECRET,
        audit_store=store_writer,
    )

    # Re-open cold from disk and verify receipt + zero raw tenant UUID bytes in SQLite/WAL files
    store_reader = ErasureAuditStore(audit_file)
    loaded = store_reader.get_receipt(receipt.receipt_id, tenant_id=tenant_uuid)
    assert loaded == receipt
    assert verify_erasure_receipt(loaded, SIGNING_SECRET) is True

    raw_tenant_str = str(tenant_uuid).encode("utf-8")
    raw_tenant_hex = tenant_uuid.hex.encode("utf-8")
    for p in audit_file.parent.iterdir():
        blob = p.read_bytes()
        assert raw_tenant_str not in blob
        assert raw_tenant_hex not in blob
