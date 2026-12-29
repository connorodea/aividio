"""Tests for disk watermark classification, S3-verified retention sweeping, and symlink guards."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from video_studio.disk_retention import (
    DiskRetentionError,
    DiskRetentionStore,
    DiskUsageSnapshot,
    DiskWatermarkPolicy,
    JobRetentionRecord,
    RetentionRunNotFoundError,
    execute_disk_eviction,
    inspect_disk_pressure,
    plan_disk_eviction,
)
from video_studio.objectstore import S3ObjectStore, object_key
from video_studio.storage import job_dir

GIB = 1024**3
REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeS3BotoClient:
    """In-memory boto3 S3 client exercising real S3ObjectStore put_file and head_object paths."""

    def __init__(self, *, fail_head_after_upload: bool = False) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, dict[str, Any]]] = {}
        self.upload_calls: list[tuple[str, str]] = []
        self.fail_head_after_upload = fail_head_after_upload

    def upload_file(
        self,
        filename: str,
        bucket: str,
        key: str,
        ExtraArgs: dict[str, Any] | None = None,
    ) -> None:
        data = Path(filename).read_bytes()
        self.upload_calls.append((bucket, key))
        if not self.fail_head_after_upload:
            self.objects[(bucket, key)] = (data, ExtraArgs or {})

    def head_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}},
                "HeadObject",
            )
        payload, meta = self.objects[(Bucket, Key)]
        return {"ContentLength": len(payload), "Metadata": meta}


def _populate_job_dir(
    data_dir: Path,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    *,
    mp4_bytes: int = 4096,
    with_srt: bool = True,
    with_timeline: bool = True,
    mtime_ts: float | None = None,
) -> Path:
    jdir = job_dir(data_dir, tenant_id, job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "output.mp4").write_bytes(b"V" * mp4_bytes)
    if with_srt:
        (jdir / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n", encoding="utf-8")
    if with_timeline:
        (jdir / "timeline.json").write_text('{"version":"1"}', encoding="utf-8")
    if mtime_ts is not None:
        for child in jdir.iterdir():
            os.utime(child, (mtime_ts, mtime_ts))
    return jdir


# ---------------------------------------------------------------------------
# (a) Production 84% Used / 12 GiB Free Watermark & Reclaim Target Math
# ---------------------------------------------------------------------------


def test_inspect_disk_pressure_live_84_percent_12gib_free_and_states(tmp_path: Path) -> None:
    policy = DiskWatermarkPolicy()

    # Live alert scenario: 75 GiB volume, 63 GiB used (84%), 12 GiB free (< 15 GiB).
    prod_snap = DiskUsageSnapshot(
        total_bytes=75 * GIB,
        used_bytes=63 * GIB,
        free_bytes=12 * GIB,
    )
    warning_rep = inspect_disk_pressure(tmp_path, policy=policy, usage_override=prod_snap)
    assert warning_rep.pressure_state == "warning"
    assert warning_rep.used_ratio == pytest.approx(0.84)
    # Must reclaim max(63 - 52.5 = 10.5 GiB, 20 - 12 = 8 GiB) = 10.5 GiB (11,274,289,152 bytes).
    expected_reclaim = (63 * GIB) - int(75 * GIB * 0.70)
    assert warning_rep.bytes_to_reclaim == expected_reclaim
    assert warning_rep.used_bytes - warning_rep.bytes_to_reclaim <= int(75 * GIB * 0.70)
    assert warning_rep.free_bytes + warning_rep.bytes_to_reclaim >= 20 * GIB

    # Healthy scenario: 100 GiB volume, 50 GiB used (50%), 50 GiB free -> 0 bytes to reclaim.
    healthy_rep = inspect_disk_pressure(
        tmp_path,
        policy=policy,
        usage_override=DiskUsageSnapshot(total_bytes=100 * GIB, used_bytes=50 * GIB, free_bytes=50 * GIB),
    )
    assert healthy_rep.pressure_state == "healthy"
    assert healthy_rep.bytes_to_reclaim == 0

    # Critical scenario: 50 GiB volume, 46 GiB used (92%), 4 GiB free (< 5 GiB).
    crit_rep = inspect_disk_pressure(
        tmp_path,
        policy=policy,
        usage_override=DiskUsageSnapshot(total_bytes=50 * GIB, used_bytes=46 * GIB, free_bytes=4 * GIB),
    )
    assert crit_rep.pressure_state == "critical"
    assert crit_rep.bytes_to_reclaim == 16 * GIB  # 20 GiB target free - 4 GiB free = 16 GiB > (46 - 35 = 11 GiB)


# ---------------------------------------------------------------------------
# (b) Dry-Run Mutates 0 Local Files and 0 S3 Objects
# ---------------------------------------------------------------------------


def test_dry_run_plans_sweep_without_mutating_files_or_s3(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    tid = uuid.uuid4()
    jid = uuid.uuid4()
    now_dt = datetime(2026, 11, 11, 20, 30, 0, tzinfo=UTC)
    jdir = _populate_job_dir(data_dir, tid, jid, mp4_bytes=8192, mtime_ts=now_dt.timestamp() - 7200)

    fake_boto = FakeS3BotoClient()
    s3_store = S3ObjectStore(bucket="ff-dryrun", client=fake_boto)
    ret_store = DiskRetentionStore(tmp_path / "retention.sqlite3")
    try:
        report = execute_disk_eviction(
            data_dir,
            jobs=[
                JobRetentionRecord(
                    tenant_id=tid,
                    job_id=jid,
                    status="succeeded",
                    finished_at=now_dt - timedelta(days=3),
                )
            ],
            object_store=s3_store,
            sync_before_evict=True,
            dry_run=True,
            usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
            store=ret_store,
            scope_id="tenant-ops",
            run_id="run_dry_01",
            now=now_dt,
        )
        assert report.dry_run is True
        assert report.planned_bytes > 8192
        assert report.reclaimed_bytes == 0
        assert report.files_deleted == 0
        assert report.s3_synced_files == 0
        assert fake_boto.upload_calls == []
        assert (jdir / "output.mp4").is_file()
        assert ret_store.get_report("tenant-ops", "run_dry_01") == report
    finally:
        ret_store.close()


# ---------------------------------------------------------------------------
# (c) Active Jobs, Active Uploads & Fresh .partial Protected; Stale Orphans Swept
# ---------------------------------------------------------------------------


def test_active_work_and_fresh_partials_untouched_while_stale_orphans_swept(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    now_dt = datetime(2026, 11, 11, 20, 30, 0, tzinfo=UTC)
    now_ts = now_dt.timestamp()
    stale_ts = now_ts - 7200.0  # 2h old (> 3600s grace)
    fresh_ts = now_ts - 300.0  # 5m old (< 3600s grace)

    tid = uuid.uuid4()
    running_jid = uuid.uuid4()
    queued_jid = uuid.uuid4()
    done_jid = uuid.uuid4()
    active_uid = uuid.uuid4()
    abandoned_uid = uuid.uuid4()

    # Running job with even an old-looking scratch file MUST NEVER be touched.
    running_dir = _populate_job_dir(data_dir, tid, running_jid, mtime_ts=stale_ts)
    (running_dir / "seg_000.partial").write_bytes(b"R" * 2048)
    os.utime(running_dir / "seg_000.partial", (stale_ts, stale_ts))

    queued_dir = _populate_job_dir(data_dir, tid, queued_jid, mtime_ts=stale_ts)

    # Terminal job with: (1) fresh .partial (keep!), (2) stale .partial (sweep!), (3) stale work/seg.mp4 (sweep!).
    done_dir = _populate_job_dir(data_dir, tid, done_jid, mtime_ts=stale_ts)
    fresh_partial = done_dir / "output.partial.mp4.partial"
    fresh_partial.write_bytes(b"F" * 1024)
    os.utime(fresh_partial, (fresh_ts, fresh_ts))

    stale_partial = done_dir / "old_encode.partial"
    stale_partial.write_bytes(b"S" * 4096)
    os.utime(stale_partial, (stale_ts, stale_ts))

    work_sub = done_dir / "work"
    work_sub.mkdir()
    stale_seg = work_sub / "seg_001.mp4"
    stale_seg.write_bytes(b"W" * 3072)
    os.utime(stale_seg, (stale_ts, stale_ts))
    os.utime(work_sub, (stale_ts, stale_ts))

    # Active upload vs abandoned upload with stale source.part.
    act_up_dir = data_dir / "tenants" / str(tid) / "uploads" / str(active_uid)
    act_up_dir.mkdir(parents=True)
    act_part = act_up_dir / "source.part"
    act_part.write_bytes(b"A" * 2048)
    os.utime(act_part, (stale_ts, stale_ts))

    aband_up_dir = data_dir / "tenants" / str(tid) / "uploads" / str(abandoned_uid)
    aband_up_dir.mkdir(parents=True)
    aband_part = aband_up_dir / "source.part"
    aband_part.write_bytes(b"Z" * 5120)
    os.utime(aband_part, (stale_ts, stale_ts))

    # object_store=None -> terminal done_jid downloadable outputs MUST stay intact (`skipped_unreplicated_jobs=1`),
    # while stale .partial, stale work/seg_001.mp4, and abandoned upload source.part ARE swept!
    report = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(tenant_id=tid, job_id=running_jid, status="running"),
            JobRetentionRecord(tenant_id=tid, job_id=queued_jid, status="queued"),
            JobRetentionRecord(
                tenant_id=tid,
                job_id=done_jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=2),
            ),
        ],
        active_uploads={(tid, active_uid)},
        object_store=None,
        orphan_grace_seconds=3600.0,
        usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
        now=now_dt,
    )

    assert report.skipped_active_jobs == 2
    assert report.skipped_unreplicated_jobs == 1
    assert report.files_deleted == 3
    assert report.reclaimed_bytes == 4096 + 3072 + 5120

    # Protected files remain 100% intact:
    assert (running_dir / "seg_000.partial").is_file()
    assert (queued_dir / "output.mp4").is_file()
    assert (done_dir / "output.mp4").is_file()
    assert fresh_partial.is_file()
    assert act_part.is_file()

    # Stale orphans removed:
    assert not stale_partial.exists()
    assert not stale_seg.exists()
    assert not aband_part.exists()


# ---------------------------------------------------------------------------
# (d) sync_before_evict=False Protects Unreplicated Jobs & Stops at Target
# ---------------------------------------------------------------------------


def test_sync_false_skips_unreplicated_evicts_oldest_first_and_stops_at_target(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    now_dt = datetime(2026, 11, 11, 20, 30, 0, tzinfo=UTC)
    tid = uuid.uuid4()

    unrep_jid = uuid.uuid4()  # Oldest (5 days ago), NOT in S3 -> MUST be skipped!
    rep_old_jid = uuid.uuid4()  # 4 days ago, in S3 -> MUST be evicted first!
    rep_new_jid = uuid.uuid4()  # 1 day ago, in S3 -> MUST stay cached because target met after rep_old_jid!

    _populate_job_dir(data_dir, tid, unrep_jid, mp4_bytes=10_000, with_srt=False, with_timeline=False)
    old_dir = _populate_job_dir(data_dir, tid, rep_old_jid, mp4_bytes=10_000, with_srt=False, with_timeline=False)
    new_dir = _populate_job_dir(data_dir, tid, rep_new_jid, mp4_bytes=10_000, with_srt=False, with_timeline=False)

    fake_boto = FakeS3BotoClient()
    s3_store = S3ObjectStore(bucket="ff-cache", client=fake_boto)
    for replicated_jid, jpath in ((rep_old_jid, old_dir), (rep_new_jid, new_dir)):
        s3_store.put_file(
            object_key(tid, replicated_jid, "output.mp4"),
            jpath / "output.mp4",
            "video/mp4",
        )

    # Construct usage snapshot needing exactly ~8,000 bytes to reach target_used_ratio (0.70):
    # total = 100_000, target_used = 70_000, used = 78_000 (8,000 bytes over target), warning_used_ratio = 0.75.
    policy = DiskWatermarkPolicy(
        warning_used_ratio=0.75,
        warning_min_free_bytes=0,
        critical_used_ratio=0.90,
        critical_min_free_bytes=0,
        target_used_ratio=0.70,
        target_min_free_bytes=0,
    )
    snap = DiskUsageSnapshot(total_bytes=100_000, used_bytes=78_000, free_bytes=22_000)

    report = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(
                tenant_id=tid,
                job_id=rep_new_jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=1),
            ),
            JobRetentionRecord(
                tenant_id=tid,
                job_id=unrep_jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=5),
            ),
            JobRetentionRecord(
                tenant_id=tid,
                job_id=rep_old_jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=4),
            ),
        ],
        object_store=s3_store,
        sync_before_evict=False,
        stop_at_target=True,
        policy=policy,
        usage_override=snap,
        now=now_dt,
    )

    assert report.bytes_to_reclaim == 8_000
    assert report.skipped_unreplicated_jobs == 1
    assert report.jobs_evicted == 1
    assert report.evicted_job_ids == (str(rep_old_jid),)
    assert report.reclaimed_bytes == 10_000

    # Unreplicated oldest job and newer S3-replicated job remain on local disk!
    assert (job_dir(data_dir, tid, unrep_jid) / "output.mp4").is_file()
    assert not (old_dir / "output.mp4").exists()
    assert (new_dir / "output.mp4").is_file()

    # When explicit expired_local_ttl_seconds=3*86400 is configured, the 5-day-old unreplicated job IS eligible.
    ttl_report = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(
                tenant_id=tid,
                job_id=unrep_jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=5),
            )
        ],
        object_store=None,
        expired_local_ttl_seconds=3 * 86400.0,
        policy=policy,
        usage_override=snap,
        now=now_dt,
    )
    assert ttl_report.jobs_evicted == 1
    assert not (job_dir(data_dir, tid, unrep_jid) / "output.mp4").exists()


# ---------------------------------------------------------------------------
# (e) sync_before_evict=True Uploads to S3, Re-Verifies exists(), Then Evicts
# ---------------------------------------------------------------------------


def test_sync_before_evict_uploads_to_s3_verifies_and_aborts_if_unverified(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    now_dt = datetime(2026, 11, 11, 20, 30, 0, tzinfo=UTC)
    tid = uuid.uuid4()
    jid = uuid.uuid4()
    jdir = _populate_job_dir(data_dir, tid, jid, mp4_bytes=6144)

    # 1) Safety check: if post-upload exists() returns False, local files MUST NOT be deleted!
    broken_boto = FakeS3BotoClient(fail_head_after_upload=True)
    broken_s3 = S3ObjectStore(bucket="ff-prod", client=broken_boto)
    aborted = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(
                tenant_id=tid,
                job_id=jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=2),
            )
        ],
        object_store=broken_s3,
        sync_before_evict=True,
        usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
        now=now_dt,
    )
    assert aborted.aborted_unverified_sync_jobs == 1
    assert aborted.jobs_evicted == 0
    assert (jdir / "output.mp4").is_file()
    assert (jdir / "captions.srt").is_file()
    assert (jdir / "timeline.json").is_file()

    # 2) Healthy S3ObjectStore: uploads output.mp4 + captions.srt + timeline.json, verifies exists(), then evicts!
    good_boto = FakeS3BotoClient()
    good_s3 = S3ObjectStore(bucket="ff-prod", client=good_boto)
    synced = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(
                tenant_id=tid,
                job_id=jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=2),
            )
        ],
        object_store=good_s3,
        sync_before_evict=True,
        usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
        now=now_dt,
    )
    assert synced.s3_synced_files == 3
    assert synced.jobs_evicted == 1
    assert synced.files_deleted == 3
    assert synced.reclaimed_bytes > 6144
    for artifact in ("output.mp4", "captions.srt", "timeline.json"):
        assert good_s3.exists(object_key(tid, jid, artifact)) is True
        assert not (jdir / artifact).exists()


# ---------------------------------------------------------------------------
# (f) Symlink Containment Guards, DiskRetentionStore 404 Isolation & AST Guard
# ---------------------------------------------------------------------------


def test_symlink_containment_store_404_isolation_and_ast_imports(tmp_path: Path) -> None:
    now_dt = datetime(2026, 11, 11, 20, 30, 0, tzinfo=UTC)
    now_ts = now_dt.timestamp()
    stale_ts = now_ts - 7200.0

    outside_canary = tmp_path / "outside_precious.bin"
    outside_canary.write_bytes(b"DO_NOT_DELETE_ME")

    # 1) Internal symlink inside a job's work/ dir is unlinked WITHOUT touching outside_canary!
    data_dir = tmp_path / "data"
    tid = uuid.uuid4()
    jid = uuid.uuid4()
    jdir = _populate_job_dir(data_dir, tid, jid, mtime_ts=stale_ts)
    work_dir = jdir / "work"
    work_dir.mkdir()
    internal_link = work_dir / "escape_target.bin"
    os.symlink(outside_canary, internal_link)

    fake_boto = FakeS3BotoClient()
    s3_store = S3ObjectStore(bucket="ff-sec", client=fake_boto)
    rep = execute_disk_eviction(
        data_dir,
        jobs=[
            JobRetentionRecord(
                tenant_id=tid,
                job_id=jid,
                status="succeeded",
                finished_at=now_dt - timedelta(days=5),
            )
        ],
        object_store=s3_store,
        sync_before_evict=True,
        usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
        now=now_dt,
    )
    assert rep.jobs_evicted == 1
    assert not internal_link.exists() and not internal_link.is_symlink()
    assert outside_canary.read_bytes() == b"DO_NOT_DELETE_ME"

    # 2) Symlinked tenants/ or <job_id> root raises DiskRetentionError (422)!
    bad_data_dir = tmp_path / "bad_data"
    bad_data_dir.mkdir()
    os.symlink(tmp_path, bad_data_dir / "tenants")
    with pytest.raises(DiskRetentionError) as sym_exc:
        plan_disk_eviction(
            bad_data_dir,
            jobs=[],
            usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
            now=now_dt,
        )
    assert sym_exc.value.status_code == 422

    bad_job_data = tmp_path / "bad_job_data"
    bad_jobs_parent = bad_job_data / "tenants" / str(tid) / "jobs"
    bad_jobs_parent.mkdir(parents=True)
    ext_dir = tmp_path / "external_job_target"
    ext_dir.mkdir()
    os.symlink(ext_dir, bad_jobs_parent / str(jid))
    with pytest.raises(DiskRetentionError) as sym_job_exc:
        plan_disk_eviction(
            bad_job_data,
            jobs=[JobRetentionRecord(tenant_id=tid, job_id=jid, status="succeeded")],
            usage_override=DiskUsageSnapshot(total_bytes=75 * GIB, used_bytes=63 * GIB, free_bytes=12 * GIB),
            now=now_dt,
        )
    assert sym_job_exc.value.status_code == 422

    # 3) DiskRetentionStore strict 404 cross-scope isolation!
    store = DiskRetentionStore(tmp_path / "ret_audit.sqlite3")
    try:
        saved = store.save_report(rep)
        assert store.get_report(rep.scope_id, rep.run_id) == saved

        with pytest.raises(RetentionRunNotFoundError) as nf_cross:
            store.get_report("other-scope", rep.run_id)
        assert nf_cross.value.status_code == 404

        with pytest.raises(RetentionRunNotFoundError) as nf_del:
            store.delete_report("other-scope", rep.run_id)
        assert nf_del.value.status_code == 404

        assert store.list_reports("other-scope") == []
        assert len(store.list_reports(rep.scope_id)) == 1
    finally:
        store.close()

    # 4) AST import boundary guard.
    import ast
    import sys

    mod_path = REPO_ROOT / "src" / "video_studio" / "disk_retention.py"
    tree = ast.parse(mod_path.read_text(encoding="utf-8"))
    allowed_roots = set(sys.stdlib_module_names) | {"__future__", "pydantic", "video_studio"}
    allowed_vs = {"video_studio.objectstore", "video_studio.storage"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                assert root in allowed_roots, f"Disallowed import {alias.name}"
                if root == "video_studio":
                    assert alias.name in allowed_vs
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            assert root in allowed_roots, f"Disallowed from-import {node.module}"
            if root == "video_studio":
                assert node.module in allowed_vs, f"Disallowed video_studio module {node.module}"
