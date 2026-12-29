"""Watermark-driven disk pressure classifier and S3-replication-verified retention sweeper.

Addresses live production disk exhaustion (e.g., ``84% used, 12 GiB free``) without risking active jobs,
active uploads, unreplicated local renders, or symlink path traversal outside ``data_dir``.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from video_studio.objectstore import ObjectStore, S3ObjectStore, object_key
from video_studio.storage import DOWNLOADABLE, available_downloads, job_dir

GIB_BYTES = 1024**3

PressureState = Literal["healthy", "warning", "critical"]
JobStatusLiteral = Literal["queued", "running", "succeeded", "failed", "cancelled"]

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SCRATCH_SUFFIXES = (".partial", ".download", ".tmp", ".part")
_SCRATCH_DIR_NAMES = frozenset({"work", "tmp", "scratch"})


class DiskRetentionError(Exception):
    """Raised when disk watermark parameters, timestamps, or symlink containment checks fail."""

    status_code: int = 422

    def __init__(self, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


class RetentionRunNotFoundError(DiskRetentionError):
    """Raised when a retention sweep report ID does not exist inside the requested scope."""

    status_code: int = 404

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=404)


def _ensure_utc_datetime(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime):
        raise DiskRetentionError(f"{field_name} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise DiskRetentionError(f"{field_name} must be timezone-aware UTC")
    return value.astimezone(UTC)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 1. Disk Watermark Policy & Pressure Classifier
# ---------------------------------------------------------------------------


class DiskUsageSnapshot(BaseModel):
    """Filesystem capacity snapshot in bytes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_bytes: int = Field(gt=0)
    used_bytes: int = Field(ge=0)
    free_bytes: int = Field(ge=0)


class DiskWatermarkPolicy(BaseModel):
    """High/low watermark thresholds and target recovery headroom."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    warning_used_ratio: float = Field(default=0.80, gt=0.0, lt=1.0)
    warning_min_free_bytes: int = Field(default=15 * GIB_BYTES, ge=0)
    critical_used_ratio: float = Field(default=0.90, gt=0.0, le=1.0)
    critical_min_free_bytes: int = Field(default=5 * GIB_BYTES, ge=0)
    target_used_ratio: float = Field(default=0.70, gt=0.0, lt=1.0)
    target_min_free_bytes: int = Field(default=20 * GIB_BYTES, ge=0)

    @model_validator(mode="after")
    def _validate_ordering(self) -> DiskWatermarkPolicy:
        if not (self.target_used_ratio < self.warning_used_ratio <= self.critical_used_ratio):
            raise ValueError(
                "Watermark ratios must satisfy target_used_ratio < warning_used_ratio <= critical_used_ratio"
            )
        if self.critical_min_free_bytes > self.warning_min_free_bytes and self.warning_min_free_bytes > 0:
            raise ValueError("critical_min_free_bytes must be <= warning_min_free_bytes")
        return self


class DiskPressureReport(BaseModel):
    """Classified disk state and exact bytes required to restore healthy watermarks."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_dir: str
    pressure_state: PressureState
    total_bytes: int
    used_bytes: int
    free_bytes: int
    used_ratio: float
    bytes_to_reclaim: int


def inspect_disk_pressure(
    data_dir: Path | str,
    *,
    policy: DiskWatermarkPolicy | None = None,
    usage_override: DiskUsageSnapshot | None = None,
) -> DiskPressureReport:
    """Classify filesystem pressure into ``healthy``, ``warning``, or ``critical`` and compute reclaim bytes."""
    root = Path(data_dir)
    if root.is_symlink():
        raise DiskRetentionError(f"data_dir must not be a symlink: {root}")

    pol = policy if policy is not None else DiskWatermarkPolicy()
    if usage_override is not None:
        snap = usage_override
    else:
        if not root.exists():
            raise DiskRetentionError(f"data_dir does not exist: {root}")
        du = shutil.disk_usage(root)
        snap = DiskUsageSnapshot(total_bytes=du.total, used_bytes=du.used, free_bytes=du.free)

    used_ratio = snap.used_bytes / snap.total_bytes
    if used_ratio >= pol.critical_used_ratio or snap.free_bytes < pol.critical_min_free_bytes:
        state: PressureState = "critical"
    elif used_ratio >= pol.warning_used_ratio or snap.free_bytes < pol.warning_min_free_bytes:
        state = "warning"
    else:
        state = "healthy"

    if state == "healthy":
        reclaim = 0
    else:
        target_max_used = math.floor(snap.total_bytes * pol.target_used_ratio)
        reclaim_for_ratio = snap.used_bytes - target_max_used
        reclaim_for_free = pol.target_min_free_bytes - snap.free_bytes
        reclaim = max(0, reclaim_for_ratio, reclaim_for_free)

    return DiskPressureReport(
        data_dir=str(root),
        pressure_state=state,
        total_bytes=snap.total_bytes,
        used_bytes=snap.used_bytes,
        free_bytes=snap.free_bytes,
        used_ratio=round(used_ratio, 6),
        bytes_to_reclaim=reclaim,
    )


# ---------------------------------------------------------------------------
# 2. Symlink-Safe Containment & S3-Replication-Verified Eviction Planner
# ---------------------------------------------------------------------------


class JobRetentionRecord(BaseModel):
    """Job lifecycle metadata supplied to the retention planner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tenant_id: uuid.UUID
    job_id: uuid.UUID
    status: JobStatusLiteral
    finished_at: datetime | None = None

    @field_validator("finished_at")
    @classmethod
    def _validate_finished_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _ensure_utc_datetime(value, field_name="finished_at")


class EvictionCandidateItem(BaseModel):
    """Single local file or symlink scheduled for sweep."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: Literal["orphan_scratch", "job_cache"]
    tenant_id: str | None = None
    job_id: str | None = None
    relative_path: str
    size_bytes: int
    is_symlink: bool = False
    needs_s3_sync: bool = False
    s3_key: str | None = None
    content_type: str | None = None


class DiskEvictionPlan(BaseModel):
    """Deterministic two-phase eviction plan produced without mutating local disk or S3."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pressure: DiskPressureReport
    stop_at_target: bool
    sync_before_evict: bool
    planned_bytes: int
    planned_orphan_bytes: int
    planned_job_bytes: int
    planned_jobs_evicted: tuple[str, ...]
    planned_s3_sync_count: int
    skipped_active_jobs: int
    skipped_unreplicated_jobs: int
    items: tuple[EvictionCandidateItem, ...]


class DiskSweepReport(BaseModel):
    """Audit report emitted by ``execute_disk_eviction`` (dry-run or live execution)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    scope_id: str
    dry_run: bool
    pressure_state: PressureState
    bytes_to_reclaim: int
    planned_bytes: int
    reclaimed_bytes: int
    files_deleted: int
    jobs_evicted: int
    evicted_job_ids: tuple[str, ...]
    s3_synced_files: int
    skipped_active_jobs: int
    skipped_unreplicated_jobs: int
    aborted_unverified_sync_jobs: int
    created_at: datetime


def _assert_structural_dir_safe(path: Path, data_root_resolved: Path, *, label: str) -> None:
    if path.is_symlink():
        raise DiskRetentionError(f"Refusing symlinked {label}: {path}")
    if path.exists():
        resolved = path.resolve()
        if resolved != data_root_resolved and data_root_resolved not in resolved.parents:
            raise DiskRetentionError(f"{label} escapes data_dir: {path}")


def _is_scratch_filename(name: str) -> bool:
    return name not in DOWNLOADABLE and name.endswith(_SCRATCH_SUFFIXES)


def _walk_non_following(directory: Path, data_root_resolved: Path) -> list[tuple[Path, os.stat_result, bool]]:
    """Collect ``(entry_path, lstat, is_symlink)`` recursively under ``directory`` without following symlinks."""
    collected: list[tuple[Path, os.stat_result, bool]] = []
    stack: list[Path] = [directory]
    while stack:
        current = stack.pop()
        _assert_structural_dir_safe(current, data_root_resolved, label="subdirectory")
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            continue

        for entry in entries:
            epath = Path(entry.path)
            is_sym = entry.is_symlink()
            lstat_res = entry.stat(follow_symlinks=False)
            if is_sym:
                # Never traverse into or stat the target of a symlink.
                parent_resolved = epath.parent.resolve()
                if parent_resolved != data_root_resolved and data_root_resolved not in parent_resolved.parents:
                    raise DiskRetentionError(f"Symlink parent escapes data_dir: {epath}")
                collected.append((epath, lstat_res, True))
            elif entry.is_dir(follow_symlinks=False):
                stack.append(epath)
            elif entry.is_file(follow_symlinks=False):
                collected.append((epath, lstat_res, False))
    collected.sort(key=lambda item: str(item[0]))
    return collected


def _scan_orphan_scratch_candidates(
    data_root: Path,
    data_root_resolved: Path,
    *,
    active_job_pairs: set[tuple[str, str]],
    active_upload_pairs: set[tuple[str, str]],
    now_ts: float,
    orphan_grace_seconds: float,
) -> list[EvictionCandidateItem]:
    candidates: list[EvictionCandidateItem] = []
    tenants_dir = data_root / "tenants"
    _assert_structural_dir_safe(tenants_dir, data_root_resolved, label="tenants directory")
    if not tenants_dir.exists():
        return candidates

    with os.scandir(tenants_dir) as t_iter:
        tenant_entries = sorted(t_iter, key=lambda e: e.name)

    for t_entry in tenant_entries:
        t_path = Path(t_entry.path)
        _assert_structural_dir_safe(t_path, data_root_resolved, label="tenant directory")
        if not t_entry.is_dir(follow_symlinks=False):
            continue
        tid_str = t_entry.name

        # 1) Non-active job directories: sweep stale *.partial/*.download/*.tmp/*.part and stale work/tmp/scratch dirs.
        jobs_parent = t_path / "jobs"
        _assert_structural_dir_safe(jobs_parent, data_root_resolved, label="tenant jobs directory")
        if jobs_parent.exists():
            with os.scandir(jobs_parent) as j_iter:
                job_entries = sorted(j_iter, key=lambda e: e.name)
            for j_entry in job_entries:
                j_path = Path(j_entry.path)
                _assert_structural_dir_safe(j_path, data_root_resolved, label="job directory")
                if not j_entry.is_dir(follow_symlinks=False):
                    continue
                jid_str = j_entry.name
                if (tid_str, jid_str) in active_job_pairs:
                    continue

                with os.scandir(j_path) as sub_iter:
                    sub_entries = sorted(sub_iter, key=lambda e: e.name)
                for sub in sub_entries:
                    sub_path = Path(sub.path)
                    is_sym = sub.is_symlink()
                    st = sub.stat(follow_symlinks=False)
                    age_s = now_ts - st.st_mtime

                    if is_sym:
                        if _is_scratch_filename(sub.name) and age_s >= orphan_grace_seconds:
                            rel = str(sub_path.relative_to(data_root))
                            candidates.append(
                                EvictionCandidateItem(
                                    phase="orphan_scratch",
                                    tenant_id=tid_str,
                                    job_id=jid_str,
                                    relative_path=rel,
                                    size_bytes=0,
                                    is_symlink=True,
                                )
                            )
                    elif sub.is_file(follow_symlinks=False):
                        if _is_scratch_filename(sub.name) and age_s >= orphan_grace_seconds:
                            rel = str(sub_path.relative_to(data_root))
                            candidates.append(
                                EvictionCandidateItem(
                                    phase="orphan_scratch",
                                    tenant_id=tid_str,
                                    job_id=jid_str,
                                    relative_path=rel,
                                    size_bytes=int(st.st_size),
                                    is_symlink=False,
                                )
                            )
                    elif sub.is_dir(follow_symlinks=False) and sub.name in _SCRATCH_DIR_NAMES:
                        for leaf_path, leaf_st, leaf_sym in _walk_non_following(sub_path, data_root_resolved):
                            if (now_ts - leaf_st.st_mtime) >= orphan_grace_seconds:
                                rel = str(leaf_path.relative_to(data_root))
                                candidates.append(
                                    EvictionCandidateItem(
                                        phase="orphan_scratch",
                                        tenant_id=tid_str,
                                        job_id=jid_str,
                                        relative_path=rel,
                                        size_bytes=0 if leaf_sym else int(leaf_st.st_size),
                                        is_symlink=leaf_sym,
                                    )
                                )

        # 2) Non-active upload dirs: sweep stale *.part/*.partial files while preserving finalized `source`.
        uploads_parent = t_path / "uploads"
        _assert_structural_dir_safe(uploads_parent, data_root_resolved, label="tenant uploads directory")
        if uploads_parent.exists():
            with os.scandir(uploads_parent) as u_iter:
                upload_entries = sorted(u_iter, key=lambda e: e.name)
            for u_entry in upload_entries:
                u_path = Path(u_entry.path)
                _assert_structural_dir_safe(u_path, data_root_resolved, label="upload directory")
                if not u_entry.is_dir(follow_symlinks=False):
                    continue
                uid_str = u_entry.name
                if (tid_str, uid_str) in active_upload_pairs:
                    continue

                with os.scandir(u_path) as uf_iter:
                    uf_entries = sorted(uf_iter, key=lambda e: e.name)
                for uf in uf_entries:
                    if uf.name == "source" or not uf.name.endswith(_SCRATCH_SUFFIXES):
                        continue
                    uf_path = Path(uf.path)
                    is_sym = uf.is_symlink()
                    st = uf.stat(follow_symlinks=False)
                    if (now_ts - st.st_mtime) >= orphan_grace_seconds:
                        rel = str(uf_path.relative_to(data_root))
                        candidates.append(
                            EvictionCandidateItem(
                                phase="orphan_scratch",
                                tenant_id=tid_str,
                                job_id=None,
                                relative_path=rel,
                                size_bytes=0 if is_sym else int(st.st_size),
                                is_symlink=is_sym,
                            )
                        )

    return candidates


def plan_disk_eviction(
    data_dir: Path | str,
    *,
    jobs: Sequence[JobRetentionRecord],
    active_jobs: Collection[tuple[uuid.UUID, uuid.UUID]] = (),
    active_uploads: Collection[tuple[uuid.UUID, uuid.UUID]] = (),
    object_store: ObjectStore | None = None,
    sync_before_evict: bool = False,
    stop_at_target: bool = True,
    orphan_grace_seconds: float = 3600.0,
    expired_local_ttl_seconds: float | None = None,
    policy: DiskWatermarkPolicy | None = None,
    usage_override: DiskUsageSnapshot | None = None,
    now: datetime | None = None,
) -> DiskEvictionPlan:
    """Plan orphan cleanup and S3-verified oldest-first terminal job cache eviction."""
    if orphan_grace_seconds < 0.0:
        raise DiskRetentionError("orphan_grace_seconds must be >= 0")
    if expired_local_ttl_seconds is not None and expired_local_ttl_seconds <= 0.0:
        raise DiskRetentionError("expired_local_ttl_seconds must be > 0 when specified")

    eval_dt = _ensure_utc_datetime(now, field_name="now") if now is not None else datetime.now(UTC)
    now_ts = eval_dt.timestamp()

    data_root = Path(data_dir)
    if data_root.is_symlink():
        raise DiskRetentionError(f"data_dir must not be a symlink: {data_root}")
    data_root.mkdir(parents=True, exist_ok=True)
    data_root_resolved = data_root.resolve()

    pressure = inspect_disk_pressure(data_root, policy=policy, usage_override=usage_override)

    explicit_active_jobs = {(str(t), str(j)) for t, j in active_jobs}
    active_upload_pairs = {(str(t), str(u)) for t, u in active_uploads}

    skipped_active_jobs = 0
    terminal_jobs: list[JobRetentionRecord] = []
    for rec in jobs:
        pair = (str(rec.tenant_id), str(rec.job_id))
        if rec.status in {"queued", "running"} or pair in explicit_active_jobs:
            skipped_active_jobs += 1
            explicit_active_jobs.add(pair)
        else:
            terminal_jobs.append(rec)

    # Validate structural job paths for all supplied job records upfront (catches symlinked job_dir even if empty).
    for rec in jobs:
        t_dir = data_root / "tenants"
        _assert_structural_dir_safe(t_dir, data_root_resolved, label="tenants directory")
        ten_dir = t_dir / str(rec.tenant_id)
        _assert_structural_dir_safe(ten_dir, data_root_resolved, label="tenant directory")
        jobs_dir = ten_dir / "jobs"
        _assert_structural_dir_safe(jobs_dir, data_root_resolved, label="tenant jobs directory")
        j_path = job_dir(data_root, rec.tenant_id, rec.job_id)
        _assert_structural_dir_safe(j_path, data_root_resolved, label="job directory")

    # Phase 1: Orphan scratch & stale .partial sweep.
    orphan_items = _scan_orphan_scratch_candidates(
        data_root,
        data_root_resolved,
        active_job_pairs=explicit_active_jobs,
        active_upload_pairs=active_upload_pairs,
        now_ts=now_ts,
        orphan_grace_seconds=orphan_grace_seconds,
    )
    already_planned_rels = {item.relative_path for item in orphan_items}
    planned_orphan_bytes = sum(item.size_bytes for item in orphan_items)

    # Phase 2: Oldest-first terminal job cache eviction.
    epoch_min = datetime.min.replace(tzinfo=UTC)
    ordered_terminal = sorted(
        terminal_jobs,
        key=lambda r: (
            r.finished_at if r.finished_at is not None else epoch_min,
            str(r.tenant_id),
            str(r.job_id),
        ),
    )

    job_items: list[EvictionCandidateItem] = []
    planned_jobs_evicted: list[str] = []
    planned_job_bytes = 0
    planned_s3_sync_count = 0
    skipped_unreplicated_jobs = 0

    for rec in ordered_terminal:
        if stop_at_target and (planned_orphan_bytes + planned_job_bytes) >= pressure.bytes_to_reclaim:
            break

        j_path = job_dir(data_root, rec.tenant_id, rec.job_id)
        if not j_path.exists():
            continue

        # Refuse symlinked downloadable artifact names so available_downloads / put_file never follow symlinks.
        for dl_name in DOWNLOADABLE:
            if (j_path / dl_name).is_symlink():
                raise DiskRetentionError(f"Downloadable artifact {dl_name!r} in {j_path} must not be a symlink")

        existing_dl = available_downloads(j_path, only_existing=True)
        ttl_expired = (
            expired_local_ttl_seconds is not None
            and rec.finished_at is not None
            and (now_ts - rec.finished_at.timestamp()) >= expired_local_ttl_seconds
        )

        sync_needed_by_name: dict[str, tuple[str, str]] = {}
        if existing_dl and not ttl_expired:
            if object_store is None:
                skipped_unreplicated_jobs += 1
                continue

            missing_s3: list[tuple[str, str, str]] = []
            for dl_name in existing_dl:
                s3_k = object_key(rec.tenant_id, rec.job_id, dl_name)
                if not object_store.exists(s3_k):
                    missing_s3.append((dl_name, s3_k, DOWNLOADABLE[dl_name]))

            if missing_s3 and not sync_before_evict:
                skipped_unreplicated_jobs += 1
                continue

            for dl_name, s3_k, ctype in missing_s3:
                sync_needed_by_name[dl_name] = (s3_k, ctype)

        # Collect evictable entries inside j_path (skipping fresh scratch files within orphan_grace_seconds).
        walked = _walk_non_following(j_path, data_root_resolved)
        this_job_candidates: list[EvictionCandidateItem] = []
        has_fresh_scratch = False
        for entry_p, entry_st, entry_sym in walked:
            rel = str(entry_p.relative_to(data_root))
            if rel in already_planned_rels:
                continue
            rel_in_job = entry_p.relative_to(j_path)
            is_top_dl = len(rel_in_job.parts) == 1 and rel_in_job.name in DOWNLOADABLE
            if not is_top_dl and _is_scratch_filename(entry_p.name):
                if (now_ts - entry_st.st_mtime) < orphan_grace_seconds:
                    has_fresh_scratch = True
                    continue

            needs_sync = False
            s3_k_val: str | None = None
            ctype_val: str | None = None
            if is_top_dl and rel_in_job.name in sync_needed_by_name:
                needs_sync = True
                s3_k_val, ctype_val = sync_needed_by_name[rel_in_job.name]

            this_job_candidates.append(
                EvictionCandidateItem(
                    phase="job_cache",
                    tenant_id=str(rec.tenant_id),
                    job_id=str(rec.job_id),
                    relative_path=rel,
                    size_bytes=0 if entry_sym else int(entry_st.st_size),
                    is_symlink=entry_sym,
                    needs_s3_sync=needs_sync,
                    s3_key=s3_k_val,
                    content_type=ctype_val,
                )
            )

        if not this_job_candidates and not has_fresh_scratch:
            continue
        if not this_job_candidates:
            continue

        for cand in this_job_candidates:
            already_planned_rels.add(cand.relative_path)
            planned_job_bytes += cand.size_bytes
            if cand.needs_s3_sync:
                planned_s3_sync_count += 1
        job_items.extend(this_job_candidates)
        planned_jobs_evicted.append(str(rec.job_id))

    all_items = tuple(orphan_items + job_items)
    return DiskEvictionPlan(
        pressure=pressure,
        stop_at_target=stop_at_target,
        sync_before_evict=sync_before_evict,
        planned_bytes=planned_orphan_bytes + planned_job_bytes,
        planned_orphan_bytes=planned_orphan_bytes,
        planned_job_bytes=planned_job_bytes,
        planned_jobs_evicted=tuple(planned_jobs_evicted),
        planned_s3_sync_count=planned_s3_sync_count,
        skipped_active_jobs=skipped_active_jobs,
        skipped_unreplicated_jobs=skipped_unreplicated_jobs,
        items=all_items,
    )


def _safe_unlink_inside_root(target: Path, data_root_resolved: Path) -> bool:
    parent_resolved = target.parent.resolve()
    if parent_resolved != data_root_resolved and data_root_resolved not in parent_resolved.parents:
        raise DiskRetentionError(f"Refusing to unlink outside data_dir: {target}")
    if not target.exists() and not target.is_symlink():
        return False
    target.unlink()
    return True


def _prune_empty_subdirs(directory: Path, data_root_resolved: Path) -> None:
    if not directory.exists() or directory.is_symlink():
        return
    _assert_structural_dir_safe(directory, data_root_resolved, label="prune directory")
    # Walk bottom-up without following symlinks.
    subdirs: list[Path] = []
    stack = [directory]
    while stack:
        cur = stack.pop()
        subdirs.append(cur)
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        except FileNotFoundError:
            continue

    for dpath in reversed(subdirs):
        if dpath == directory:
            continue
        try:
            dpath.rmdir()
        except OSError:
            pass


def execute_disk_eviction(
    data_dir: Path | str,
    *,
    jobs: Sequence[JobRetentionRecord],
    active_jobs: Collection[tuple[uuid.UUID, uuid.UUID]] = (),
    active_uploads: Collection[tuple[uuid.UUID, uuid.UUID]] = (),
    object_store: ObjectStore | None = None,
    sync_before_evict: bool = False,
    stop_at_target: bool = True,
    orphan_grace_seconds: float = 3600.0,
    expired_local_ttl_seconds: float | None = None,
    dry_run: bool = False,
    policy: DiskWatermarkPolicy | None = None,
    usage_override: DiskUsageSnapshot | None = None,
    store: DiskRetentionStore | None = None,
    scope_id: str = "global",
    run_id: str | None = None,
    now: datetime | None = None,
) -> DiskSweepReport:
    """Execute (or dry-run) a watermark-driven disk retention sweep and persist an audit report."""
    if not _SAFE_ID_RE.match(scope_id):
        raise DiskRetentionError(f"Invalid scope_id: {scope_id!r}")
    resolved_run_id = run_id if run_id is not None else f"run_{uuid.uuid4().hex}"
    if not _SAFE_ID_RE.match(resolved_run_id):
        raise DiskRetentionError(f"Invalid run_id: {resolved_run_id!r}")

    created_ts = _ensure_utc_datetime(now, field_name="now") if now is not None else datetime.now(UTC)

    plan = plan_disk_eviction(
        data_dir,
        jobs=jobs,
        active_jobs=active_jobs,
        active_uploads=active_uploads,
        object_store=object_store,
        sync_before_evict=sync_before_evict,
        stop_at_target=stop_at_target,
        orphan_grace_seconds=orphan_grace_seconds,
        expired_local_ttl_seconds=expired_local_ttl_seconds,
        policy=policy,
        usage_override=usage_override,
        now=created_ts,
    )

    if dry_run:
        dry_report = DiskSweepReport(
            run_id=resolved_run_id,
            scope_id=scope_id,
            dry_run=True,
            pressure_state=plan.pressure.pressure_state,
            bytes_to_reclaim=plan.pressure.bytes_to_reclaim,
            planned_bytes=plan.planned_bytes,
            reclaimed_bytes=0,
            files_deleted=0,
            jobs_evicted=0,
            evicted_job_ids=(),
            s3_synced_files=0,
            skipped_active_jobs=plan.skipped_active_jobs,
            skipped_unreplicated_jobs=plan.skipped_unreplicated_jobs,
            aborted_unverified_sync_jobs=0,
            created_at=created_ts,
        )
        if store is not None:
            store.save_report(dry_report)
        return dry_report

    data_root = Path(data_dir)
    data_root_resolved = data_root.resolve()

    reclaimed_bytes = 0
    files_deleted = 0
    s3_synced_files = 0
    aborted_sync_jobs = 0
    evicted_job_ids: list[str] = []

    # Execute Phase 1 orphan scratch deletions.
    touched_job_dirs: set[Path] = set()
    for item in plan.items:
        if item.phase != "orphan_scratch":
            continue
        fpath = data_root / item.relative_path
        if _safe_unlink_inside_root(fpath, data_root_resolved):
            files_deleted += 1
            reclaimed_bytes += item.size_bytes
            if item.tenant_id and item.job_id:
                touched_job_dirs.add(data_root / "tenants" / item.tenant_id / "jobs" / item.job_id)

    for jdir_p in sorted(touched_job_dirs):
        _prune_empty_subdirs(jdir_p, data_root_resolved)

    # Group Phase 2 job_cache items by (tenant_id, job_id) preserving deterministic oldest-first order.
    grouped_job_items: dict[tuple[str, str], list[EvictionCandidateItem]] = {}
    for item in plan.items:
        if item.phase == "job_cache" and item.tenant_id and item.job_id:
            grouped_job_items.setdefault((item.tenant_id, item.job_id), []).append(item)

    for (tid_str, jid_str), j_items in grouped_job_items.items():
        sync_aborted = False
        synced_this_job = 0
        for item in j_items:
            if not item.needs_s3_sync:
                continue
            if object_store is None or item.s3_key is None or item.content_type is None:
                sync_aborted = True
                break
            local_file = data_root / item.relative_path
            if local_file.is_symlink() or not local_file.is_file():
                raise DiskRetentionError(f"Refusing S3 sync of missing or symlinked file: {local_file}")
            object_store.put_file(item.s3_key, local_file, item.content_type)
            if not object_store.exists(item.s3_key):
                sync_aborted = True
                break
            synced_this_job += 1

        if sync_aborted:
            aborted_sync_jobs += 1
            continue

        s3_synced_files += synced_this_job
        deleted_in_job = 0
        for item in j_items:
            local_file = data_root / item.relative_path
            if _safe_unlink_inside_root(local_file, data_root_resolved):
                files_deleted += 1
                deleted_in_job += 1
                reclaimed_bytes += item.size_bytes

        jdir_path = data_root / "tenants" / tid_str / "jobs" / jid_str
        _prune_empty_subdirs(jdir_path, data_root_resolved)
        try:
            jdir_path.rmdir()
        except OSError:
            pass

        if deleted_in_job > 0:
            evicted_job_ids.append(jid_str)

    report = DiskSweepReport(
        run_id=resolved_run_id,
        scope_id=scope_id,
        dry_run=False,
        pressure_state=plan.pressure.pressure_state,
        bytes_to_reclaim=plan.pressure.bytes_to_reclaim,
        planned_bytes=plan.planned_bytes,
        reclaimed_bytes=reclaimed_bytes,
        files_deleted=files_deleted,
        jobs_evicted=len(evicted_job_ids),
        evicted_job_ids=tuple(evicted_job_ids),
        s3_synced_files=s3_synced_files,
        skipped_active_jobs=plan.skipped_active_jobs,
        skipped_unreplicated_jobs=plan.skipped_unreplicated_jobs,
        aborted_unverified_sync_jobs=aborted_sync_jobs,
        created_at=created_ts,
    )
    if store is not None:
        store.save_report(report)
    return report


# ---------------------------------------------------------------------------
# 3. SQLite WAL Audit Store (`DiskRetentionStore`)
# ---------------------------------------------------------------------------


_INIT_RETENTION_STORE_SQL = """
CREATE TABLE IF NOT EXISTS disk_retention_runs (
    scope_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    dry_run INTEGER NOT NULL,
    pressure_state TEXT NOT NULL,
    bytes_to_reclaim INTEGER NOT NULL,
    reclaimed_bytes INTEGER NOT NULL,
    files_deleted INTEGER NOT NULL,
    jobs_evicted INTEGER NOT NULL,
    s3_synced_files INTEGER NOT NULL,
    skipped_active_jobs INTEGER NOT NULL,
    skipped_unreplicated_jobs INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    report_json TEXT NOT NULL,
    PRIMARY KEY (scope_id, run_id)
);

CREATE INDEX IF NOT EXISTS idx_disk_retention_runs_scope_created
    ON disk_retention_runs (scope_id, created_at DESC);
"""


class DiskRetentionStore:
    """SQLite WAL store for dry-run and live disk retention reports with strict 404 scope isolation."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._conn.executescript(_INIT_RETENTION_STORE_SQL)
        self._conn.commit()
        # Reference S3ObjectStore in module namespace so callers/re-exports can access it directly.
        self._s3_cls = S3ObjectStore

    def close(self) -> None:
        self._conn.close()

    def save_report(self, report: DiskSweepReport) -> DiskSweepReport:
        payload_json = _canonical_json(report.model_dump(mode="json"))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO disk_retention_runs (
                    scope_id, run_id, dry_run, pressure_state, bytes_to_reclaim,
                    reclaimed_bytes, files_deleted, jobs_evicted, s3_synced_files,
                    skipped_active_jobs, skipped_unreplicated_jobs, created_at, report_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_id, run_id) DO UPDATE SET
                    dry_run = excluded.dry_run,
                    pressure_state = excluded.pressure_state,
                    bytes_to_reclaim = excluded.bytes_to_reclaim,
                    reclaimed_bytes = excluded.reclaimed_bytes,
                    files_deleted = excluded.files_deleted,
                    jobs_evicted = excluded.jobs_evicted,
                    s3_synced_files = excluded.s3_synced_files,
                    skipped_active_jobs = excluded.skipped_active_jobs,
                    skipped_unreplicated_jobs = excluded.skipped_unreplicated_jobs,
                    created_at = excluded.created_at,
                    report_json = excluded.report_json
                """,
                (
                    report.scope_id,
                    report.run_id,
                    1 if report.dry_run else 0,
                    report.pressure_state,
                    report.bytes_to_reclaim,
                    report.reclaimed_bytes,
                    report.files_deleted,
                    report.jobs_evicted,
                    report.s3_synced_files,
                    report.skipped_active_jobs,
                    report.skipped_unreplicated_jobs,
                    report.created_at.astimezone(UTC).isoformat(),
                    payload_json,
                ),
            )
        return report

    def get_report(self, scope_id: str, run_id: str) -> DiskSweepReport:
        row = self._conn.execute(
            "SELECT report_json FROM disk_retention_runs WHERE scope_id = ? AND run_id = ?",
            (scope_id, run_id),
        ).fetchone()
        if row is None:
            raise RetentionRunNotFoundError(f"Retention run {run_id!r} not found")
        return DiskSweepReport.model_validate_json(str(row["report_json"]))

    def list_reports(self, scope_id: str, *, limit: int = 50) -> list[DiskSweepReport]:
        if limit <= 0:
            raise DiskRetentionError("limit must be > 0")
        rows = self._conn.execute(
            """
            SELECT report_json FROM disk_retention_runs
            WHERE scope_id = ?
            ORDER BY created_at DESC, run_id DESC
            LIMIT ?
            """,
            (scope_id, limit),
        ).fetchall()
        return [DiskSweepReport.model_validate_json(str(r["report_json"])) for r in rows]

    def delete_report(self, scope_id: str, run_id: str) -> None:
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM disk_retention_runs WHERE scope_id = ? AND run_id = ?",
                (scope_id, run_id),
            )
            if cur.rowcount == 0:
                raise RetentionRunNotFoundError(f"Retention run {run_id!r} not found")
