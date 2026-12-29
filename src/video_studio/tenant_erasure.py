"""FK-safe tenant & account data erasure with tamper-evident GDPR receipts.

Deletes (or anonymizes for operator spend accounting) all tenant-linked database rows in
strict foreign-key topological order across every table in Base.metadata, purges S3
prefix objects and local tenant directories with O_NOFOLLOW/symlink containment, and
issues HMAC-SHA256 signed non-PII erasure receipts.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import uuid
from collections.abc import Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import delete, func, inspect, or_, select, update
from sqlalchemy.orm import Session

from video_studio.db import (
    AgentLedgerEntry,
    AgentSchedule,
    Base,
    Job,
    JobStatus,
    Tenant,
    utcnow,
)
from video_studio.objectstore import ObjectStore

with suppress(ImportError):
    import video_studio.resolve_journal as _resolve_journal  # noqa: F401

LedgerPolicy = Literal["anonymize", "purge"]

# Global non-tenant tables that must never be modified during single-tenant erasure.
GLOBAL_NON_TENANT_TABLES: frozenset[str] = frozenset({"stripe_events"})

# Explicit leaf-to-root deletion order satisfying all RESTRICT, CASCADE, SET NULL,
# and parent-join child tables across Base.metadata (excluding agent_ledger & tenants).
_ORDERED_TENANT_TABLES: tuple[str, ...] = (
    # Commissioning RESTRICT chain (leaf -> root before channel_profiles)
    "commission_handoff_attempts",
    "commission_receipts",
    "commission_briefs",
    "commission_decisions",
    "commission_revisions",
    "commissions",
    "commissioning_runs",
    "commissioning_evidence_items",
    "commissioning_evidence_snapshots",
    # Agent subsystem (leaf -> root)
    "agent_actions",
    "agent_events",
    "agent_outcomes",
    "agent_notes",
    "agent_occurrences",
    "agent_alerts",
    "agent_messages",
    "agent_runs",
    "agent_conversations",
    "agent_schedules",
    # Studio, A/B experiments, publications (RESTRICT on channel_profiles), resolve, webhooks, drafts
    "studio_usage",
    "studio_edits",
    "studio_projects",
    "experiment_observations",
    "experiment_variants",
    "experiments",
    "publications",
    "resolve_mutation_attempts",
    "webhook_deliveries",
    "drafts",
    # Jobs (self-referential source_job_id nulled before delete) -> channel_profiles / uploads / batches
    "jobs",
    "channel_profile_versions",
    "channel_profiles",
    "uploads",
    "batches",
    # Direct tenant leaf tables
    "caption_fonts",
    "presets",
    "webhook_secrets",
    "voicebox_connections",
    "platform_connections",
    "llm_calls",
    "stripe_subscriptions",
    "api_keys",
)


class TenantErasureError(ValueError):
    """Raised when an erasure input, secret, policy, or filesystem path is invalid."""

    status_code: int = 422


class TenantNotFoundError(TenantErasureError):
    """Raised when a tenant or erasure receipt does not exist or mismatches."""

    status_code: int = 404


class ActiveWorkConflictError(TenantErasureError):
    """Raised when active jobs or schedules exist and force_cancel_active is False."""

    status_code: int = 409


@dataclass(frozen=True)
class TenantErasurePlan:
    """Read-only dry-run inventory of everything that will be erased for one tenant."""

    tenant_id: str
    tenant_id_sha256: str
    ledger_policy: LedgerPolicy
    active_jobs: int
    active_schedules: int
    table_counts: dict[str, int]
    ledger_rows_to_anonymize: int
    local_files: int
    local_bytes: int
    deletion_order: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "tenant_id_sha256": self.tenant_id_sha256,
            "ledger_policy": self.ledger_policy,
            "active_jobs": self.active_jobs,
            "active_schedules": self.active_schedules,
            "table_counts": dict(self.table_counts),
            "ledger_rows_to_anonymize": self.ledger_rows_to_anonymize,
            "local_files": self.local_files,
            "local_bytes": self.local_bytes,
            "deletion_order": list(self.deletion_order),
        }


@dataclass(frozen=True)
class ErasureReceipt:
    """Tamper-evident HMAC-SHA256 GDPR erasure certificate containing zero raw PII."""

    receipt_id: str
    tenant_id_sha256: str
    erased_at: str
    table_counts: dict[str, int]
    ledger_rows_anonymized: int
    s3_objects_deleted: int
    local_files_deleted: int
    local_bytes_deleted: int
    ledger_policy: LedgerPolicy
    hmac_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "tenant_id_sha256": self.tenant_id_sha256,
            "erased_at": self.erased_at,
            "table_counts": dict(sorted(self.table_counts.items())),
            "ledger_rows_anonymized": self.ledger_rows_anonymized,
            "s3_objects_deleted": self.s3_objects_deleted,
            "local_files_deleted": self.local_files_deleted,
            "local_bytes_deleted": self.local_bytes_deleted,
            "ledger_policy": self.ledger_policy,
            "hmac_sha256": self.hmac_sha256,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> ErasureReceipt:
        if not isinstance(payload, Mapping):
            raise TenantErasureError("receipt payload must be a mapping")
        try:
            policy = _validate_ledger_policy(str(payload["ledger_policy"]))
            raw_counts = payload["table_counts"]
            if not isinstance(raw_counts, Mapping):
                raise TenantErasureError("table_counts must be a mapping")
            return cls(
                receipt_id=str(_norm_uuid(payload["receipt_id"], "receipt_id")),
                tenant_id_sha256=str(payload["tenant_id_sha256"]),
                erased_at=str(payload["erased_at"]),
                table_counts={str(k): int(v) for k, v in sorted(raw_counts.items())},
                ledger_rows_anonymized=int(payload["ledger_rows_anonymized"]),
                s3_objects_deleted=int(payload["s3_objects_deleted"]),
                local_files_deleted=int(payload["local_files_deleted"]),
                local_bytes_deleted=int(payload["local_bytes_deleted"]),
                ledger_policy=policy,
                hmac_sha256=str(payload["hmac_sha256"]),
            )
        except KeyError as exc:
            raise TenantErasureError(f"missing receipt field: {exc}") from exc


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _norm_uuid(value: uuid.UUID | str, label: str = "tenant_id") -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        raise TenantErasureError(f"{label} must be a valid UUID")
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise TenantErasureError(f"{label} must be a valid UUID") from exc


def _validate_ledger_policy(policy: str) -> LedgerPolicy:
    if policy not in ("anonymize", "purge"):
        raise TenantErasureError(f"unsupported ledger_policy: {policy!r}")
    return policy  # type: ignore[return-value]


def compute_tenant_id_sha256(tenant_id: uuid.UUID | str) -> str:
    """Return one-way SHA-256 hex digest of canonical tenant UUID string."""
    canonical = str(_norm_uuid(tenant_id, "tenant_id"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _receipt_signing_payload(
    *,
    receipt_id: str,
    tenant_id_sha256: str,
    erased_at: str,
    table_counts: Mapping[str, int],
    ledger_rows_anonymized: int,
    s3_objects_deleted: int,
    local_files_deleted: int,
    local_bytes_deleted: int,
    ledger_policy: LedgerPolicy,
) -> bytes:
    canonical_obj = {
        "erased_at": erased_at,
        "ledger_policy": ledger_policy,
        "ledger_rows_anonymized": int(ledger_rows_anonymized),
        "local_bytes_deleted": int(local_bytes_deleted),
        "local_files_deleted": int(local_files_deleted),
        "receipt_id": receipt_id,
        "s3_objects_deleted": int(s3_objects_deleted),
        "table_counts": {str(k): int(v) for k, v in sorted(table_counts.items())},
        "tenant_id_sha256": tenant_id_sha256,
    }
    return json.dumps(canonical_obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sign_erasure_receipt(
    *,
    receipt_id: uuid.UUID | str,
    tenant_id_sha256: str,
    erased_at: str,
    table_counts: Mapping[str, int],
    ledger_rows_anonymized: int,
    s3_objects_deleted: int,
    local_files_deleted: int,
    local_bytes_deleted: int,
    ledger_policy: LedgerPolicy,
    signing_secret: str,
) -> ErasureReceipt:
    """Create and HMAC-SHA256 sign a tamper-evident ErasureReceipt."""
    if not isinstance(signing_secret, str) or not signing_secret.strip():
        raise TenantErasureError("signing_secret must be a non-empty string")
    valid_policy = _validate_ledger_policy(ledger_policy)
    r_id = str(_norm_uuid(receipt_id, "receipt_id"))
    if len(tenant_id_sha256) != 64 or any(c not in "0123456789abcdef" for c in tenant_id_sha256):
        raise TenantErasureError("tenant_id_sha256 must be a lowercase 64-char hex digest")
    sorted_counts = {str(k): int(v) for k, v in sorted(table_counts.items())}
    msg = _receipt_signing_payload(
        receipt_id=r_id,
        tenant_id_sha256=tenant_id_sha256,
        erased_at=erased_at,
        table_counts=sorted_counts,
        ledger_rows_anonymized=int(ledger_rows_anonymized),
        s3_objects_deleted=int(s3_objects_deleted),
        local_files_deleted=int(local_files_deleted),
        local_bytes_deleted=int(local_bytes_deleted),
        ledger_policy=valid_policy,
    )
    digest = hmac.new(signing_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return ErasureReceipt(
        receipt_id=r_id,
        tenant_id_sha256=tenant_id_sha256,
        erased_at=erased_at,
        table_counts=sorted_counts,
        ledger_rows_anonymized=int(ledger_rows_anonymized),
        s3_objects_deleted=int(s3_objects_deleted),
        local_files_deleted=int(local_files_deleted),
        local_bytes_deleted=int(local_bytes_deleted),
        ledger_policy=valid_policy,
        hmac_sha256=digest,
    )


def verify_erasure_receipt(receipt: ErasureReceipt, signing_secret: str) -> bool:
    """Constant-time HMAC-SHA256 verification of an ErasureReceipt."""
    if not isinstance(receipt, ErasureReceipt):
        return False
    if not isinstance(signing_secret, str) or not signing_secret.strip():
        return False
    if not isinstance(receipt.hmac_sha256, str) or len(receipt.hmac_sha256) != 64:
        return False
    try:
        valid_policy = _validate_ledger_policy(receipt.ledger_policy)
        r_id = str(_norm_uuid(receipt.receipt_id, "receipt_id"))
        msg = _receipt_signing_payload(
            receipt_id=r_id,
            tenant_id_sha256=receipt.tenant_id_sha256,
            erased_at=receipt.erased_at,
            table_counts=receipt.table_counts,
            ledger_rows_anonymized=receipt.ledger_rows_anonymized,
            s3_objects_deleted=receipt.s3_objects_deleted,
            local_files_deleted=receipt.local_files_deleted,
            local_bytes_deleted=receipt.local_bytes_deleted,
            ledger_policy=valid_policy,
        )
    except Exception:
        return False
    expected = hmac.new(signing_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(receipt.hmac_sha256, expected)


def _resolve_deletion_plan_tables(existing_tables: set[str]) -> tuple[str, ...]:
    ordered: list[str] = [t for t in _ORDERED_TENANT_TABLES if t in existing_tables]
    known = set(ordered) | GLOBAL_NON_TENANT_TABLES | {"agent_ledger", "tenants"}
    for tbl in reversed(Base.metadata.sorted_tables):
        if tbl.name in existing_tables and tbl.name not in known and "tenant_id" in tbl.c:
            ordered.append(tbl.name)
            known.add(tbl.name)
    if "tenants" in existing_tables:
        ordered.append("tenants")
    return tuple(ordered)


def _table_tenant_where(table_name: str, t_uuid: uuid.UUID):
    tables = Base.metadata.tables
    tbl = tables[table_name]
    if table_name == "tenants":
        return tbl.c.id == t_uuid
    if table_name == "agent_messages":
        convs = tables["agent_conversations"]
        return tbl.c.conversation_id.in_(select(convs.c.id).where(convs.c.tenant_id == t_uuid))
    if table_name == "channel_profile_versions":
        profiles = tables["channel_profiles"]
        return tbl.c.profile_id.in_(select(profiles.c.id).where(profiles.c.tenant_id == t_uuid))
    if table_name == "experiment_observations":
        exps = tables["experiments"]
        return tbl.c.experiment_id.in_(select(exps.c.id).where(exps.c.tenant_id == t_uuid))
    if table_name == "experiment_variants":
        exps = tables["experiments"]
        jobs_tbl = tables["jobs"]
        return or_(
            tbl.c.experiment_id.in_(select(exps.c.id).where(exps.c.tenant_id == t_uuid)),
            tbl.c.job_id.in_(select(jobs_tbl.c.id).where(jobs_tbl.c.tenant_id == t_uuid)),
        )
    if "tenant_id" in tbl.c:
        return tbl.c.tenant_id == t_uuid
    raise TenantErasureError(f"table {table_name!r} has no tenant scoping rule")


def _ledger_where(t_uuid: uuid.UUID, existing_tables: set[str]):
    ledger_tbl = Base.metadata.tables["agent_ledger"]
    cond = ledger_tbl.c.tenant_id == t_uuid
    if "agent_runs" in existing_tables:
        runs_tbl = Base.metadata.tables["agent_runs"]
        cond = or_(cond, ledger_tbl.c.run_id.in_(select(runs_tbl.c.id).where(runs_tbl.c.tenant_id == t_uuid)))
    return cond


def _validate_tenant_local_root(data_dir: Path | None, t_uuid: uuid.UUID) -> tuple[Path | None, Path | None]:
    """Validate <data_dir>/tenants/<tenant_uuid> containment without following symlinks."""
    if data_dir is None:
        return None, None
    raw_data = Path(data_dir)
    if raw_data.is_symlink():
        raise TenantErasureError(f"symlink data_dir rejected: {raw_data}")
    if not raw_data.exists():
        return None, None
    if not raw_data.is_dir():
        raise TenantErasureError(f"data_dir is not a directory: {raw_data}")

    resolved_data = raw_data.resolve()
    tenants_root = resolved_data / "tenants"
    if tenants_root.is_symlink():
        raise TenantErasureError(f"symlink tenants directory rejected: {tenants_root}")
    if not tenants_root.exists():
        return None, None
    if not tenants_root.is_dir() or not tenants_root.resolve().is_relative_to(resolved_data):
        raise TenantErasureError(f"invalid tenants directory: {tenants_root}")

    resolved_tenants = tenants_root.resolve()
    tenant_dir = resolved_tenants / str(t_uuid)
    if tenant_dir.is_symlink():
        raise TenantErasureError(f"symlink tenant directory rejected: {tenant_dir}")
    if not tenant_dir.exists():
        return resolved_tenants, None
    if not tenant_dir.is_dir() or not tenant_dir.resolve().is_relative_to(resolved_tenants):
        raise TenantErasureError(f"invalid tenant directory: {tenant_dir}")
    return resolved_tenants, tenant_dir


def _scan_local_tree_stats(target_dir: Path, containment_root: Path) -> tuple[int, int]:
    """Count entries and regular-file bytes inside target_dir without following symlinks."""
    files_count = 0
    bytes_count = 0
    with os.scandir(target_dir) as it:
        for entry in it:
            if entry.is_symlink():
                files_count += 1
                continue
            if entry.is_dir(follow_symlinks=False):
                sub_path = Path(entry.path)
                if not sub_path.resolve().is_relative_to(containment_root):
                    raise TenantErasureError(f"directory escaped containment root: {sub_path}")
                sub_files, sub_bytes = _scan_local_tree_stats(sub_path, containment_root)
                files_count += sub_files
                bytes_count += sub_bytes
            else:
                st = entry.stat(follow_symlinks=False)
                files_count += 1
                bytes_count += int(st.st_size)
    return files_count, bytes_count


def _safe_purge_local_tree(target_dir: Path, containment_root: Path) -> tuple[int, int]:
    """Delete target_dir contents safely, unlinking internal symlinks without traversing them."""
    if target_dir.is_symlink() or not target_dir.resolve().is_relative_to(containment_root):
        raise TenantErasureError(f"refusing to purge uncontained path: {target_dir}")
    files_deleted = 0
    bytes_deleted = 0
    with os.scandir(target_dir) as it:
        for entry in it:
            entry_path = Path(entry.path)
            if entry.is_symlink():
                entry_path.unlink()
                files_deleted += 1
                continue
            if entry.is_dir(follow_symlinks=False):
                if not entry_path.resolve().is_relative_to(containment_root):
                    raise TenantErasureError(f"directory escaped containment root: {entry_path}")
                sub_files, sub_bytes = _safe_purge_local_tree(entry_path, containment_root)
                files_deleted += sub_files
                bytes_deleted += sub_bytes
            else:
                st = entry.stat(follow_symlinks=False)
                entry_path.unlink()
                files_deleted += 1
                bytes_deleted += int(st.st_size)
    target_dir.rmdir()
    return files_deleted, bytes_deleted


def _require_tenant_exists(session: Session, t_uuid: uuid.UUID) -> None:
    found = session.scalar(select(Tenant.id).where(Tenant.id == t_uuid))
    if found is None:
        raise TenantNotFoundError(f"tenant {t_uuid} not found")


def _count_active_work(session: Session, t_uuid: uuid.UUID, existing_tables: set[str]) -> tuple[int, int]:
    active_jobs = 0
    if "jobs" in existing_tables:
        active_jobs = int(
            session.scalar(
                select(func.count())
                .select_from(Job)
                .where(
                    Job.tenant_id == t_uuid,
                    Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
                )
            )
            or 0
        )
    active_schedules = 0
    if "agent_schedules" in existing_tables:
        active_schedules = int(
            session.scalar(
                select(func.count())
                .select_from(AgentSchedule)
                .where(
                    AgentSchedule.tenant_id == t_uuid,
                    AgentSchedule.status == "active",
                )
            )
            or 0
        )
    return active_jobs, active_schedules


def plan_tenant_erasure(
    session: Session,
    tenant_id: uuid.UUID | str,
    *,
    data_dir: Path | None = None,
    ledger_policy: LedgerPolicy = "anonymize",
) -> TenantErasurePlan:
    """Compute a complete read-only erasure inventory without mutating DB, disk, or S3."""
    t_uuid = _norm_uuid(tenant_id, "tenant_id")
    valid_policy = _validate_ledger_policy(ledger_policy)
    tenants_root, tenant_dir = _validate_tenant_local_root(data_dir, t_uuid)

    _require_tenant_exists(session, t_uuid)
    existing_tables = set(inspect(session.connection()).get_table_names())
    active_jobs, active_schedules = _count_active_work(session, t_uuid, existing_tables)

    deletion_order = _resolve_deletion_plan_tables(existing_tables)
    table_counts: dict[str, int] = {}

    ledger_rows_to_anonymize = 0
    if "agent_ledger" in existing_tables:
        ledger_tbl = Base.metadata.tables["agent_ledger"]
        l_count = int(
            session.scalar(select(func.count()).select_from(ledger_tbl).where(_ledger_where(t_uuid, existing_tables)))
            or 0
        )
        if valid_policy == "anonymize":
            ledger_rows_to_anonymize = l_count
            table_counts["agent_ledger"] = 0
        else:
            table_counts["agent_ledger"] = l_count

    for table_name in deletion_order:
        tbl = Base.metadata.tables[table_name]
        cond = _table_tenant_where(table_name, t_uuid)
        cnt = int(session.scalar(select(func.count()).select_from(tbl).where(cond)) or 0)
        table_counts[table_name] = cnt

    local_files = 0
    local_bytes = 0
    if tenant_dir is not None and tenants_root is not None:
        local_files, local_bytes = _scan_local_tree_stats(tenant_dir, tenants_root)

    return TenantErasurePlan(
        tenant_id=str(t_uuid),
        tenant_id_sha256=compute_tenant_id_sha256(t_uuid),
        ledger_policy=valid_policy,
        active_jobs=active_jobs,
        active_schedules=active_schedules,
        table_counts=table_counts,
        ledger_rows_to_anonymize=ledger_rows_to_anonymize,
        local_files=local_files,
        local_bytes=local_bytes,
        deletion_order=deletion_order,
    )


def execute_tenant_erasure(
    session: Session,
    tenant_id: uuid.UUID | str,
    *,
    signing_secret: str,
    data_dir: Path | None = None,
    object_store: ObjectStore | None = None,
    force_cancel_active: bool = False,
    ledger_policy: LedgerPolicy = "anonymize",
    audit_store: ErasureAuditStore | None = None,
) -> ErasureReceipt:
    """Atomically erase all tenant DB rows, S3 objects, and local files, returning a signed GDPR receipt."""
    t_uuid = _norm_uuid(tenant_id, "tenant_id")
    valid_policy = _validate_ledger_policy(ledger_policy)
    if not isinstance(signing_secret, str) or not signing_secret.strip():
        raise TenantErasureError("signing_secret must be a non-empty string")

    # Pre-flight filesystem symlink & containment validation BEFORE mutating DB or S3.
    tenants_root, tenant_dir = _validate_tenant_local_root(data_dir, t_uuid)
    if audit_store is not None and not isinstance(audit_store, ErasureAuditStore):
        raise TenantErasureError("audit_store must be an ErasureAuditStore instance")

    _require_tenant_exists(session, t_uuid)
    existing_tables = set(inspect(session.connection()).get_table_names())
    active_jobs, active_schedules = _count_active_work(session, t_uuid, existing_tables)

    if (active_jobs > 0 or active_schedules > 0) and not force_cancel_active:
        raise ActiveWorkConflictError(
            f"tenant {t_uuid} has active work (active_jobs={active_jobs}, active_schedules={active_schedules}); "
            "cancel active work first or pass force_cancel_active=True"
        )

    deletion_order = _resolve_deletion_plan_tables(existing_tables)
    table_counts: dict[str, int] = {}
    ledger_rows_anonymized = 0
    sync_opts = {"synchronize_session": False}

    try:
        if active_jobs > 0 and "jobs" in existing_tables:
            now_dt = utcnow()
            session.execute(
                update(Job)
                .where(
                    Job.tenant_id == t_uuid,
                    Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
                )
                .values(
                    status=JobStatus.CANCELLED,
                    cancel_requested=True,
                    finished_at=now_dt,
                ),
                execution_options=sync_opts,
            )
        if active_schedules > 0 and "agent_schedules" in existing_tables:
            now_dt = utcnow()
            session.execute(
                update(AgentSchedule)
                .where(
                    AgentSchedule.tenant_id == t_uuid,
                    AgentSchedule.status == "active",
                )
                .values(
                    status="cancelled",
                    next_run_at=None,
                    updated_at=now_dt,
                ),
                execution_options=sync_opts,
            )

        # 1. Handle agent_ledger BEFORE deleting agent_runs and tenants.
        if "agent_ledger" in existing_tables:
            ledger_cond = _ledger_where(t_uuid, existing_tables)
            if valid_policy == "anonymize":
                res = session.execute(
                    update(AgentLedgerEntry).where(ledger_cond).values(tenant_id=None, run_id=None, note=None),
                    execution_options=sync_opts,
                )
                ledger_rows_anonymized = int(res.rowcount or 0)
                table_counts["agent_ledger"] = 0
            else:
                res = session.execute(
                    delete(AgentLedgerEntry).where(ledger_cond),
                    execution_options=sync_opts,
                )
                table_counts["agent_ledger"] = int(res.rowcount or 0)

        # 2. Break self-referential nullable FK on jobs.source_job_id before deleting jobs.
        if "jobs" in existing_tables:
            jobs_tbl = Base.metadata.tables["jobs"]
            session.execute(
                update(jobs_tbl).where(jobs_tbl.c.tenant_id == t_uuid).values(source_job_id=None),
                execution_options=sync_opts,
            )

        # 3. Delete all tenant-owned rows in strict leaf-to-root FK order (tenants last).
        for table_name in deletion_order:
            tbl = Base.metadata.tables[table_name]
            cond = _table_tenant_where(table_name, t_uuid)
            res = session.execute(delete(tbl).where(cond), execution_options=sync_opts)
            table_counts[table_name] = int(res.rowcount or 0)

        session.commit()
        session.expunge_all()
    except Exception:
        session.rollback()
        raise

    s3_deleted = 0
    if object_store is not None:
        s3_deleted = int(object_store.delete_prefix(f"tenants/{t_uuid}/"))

    local_files_deleted = 0
    local_bytes_deleted = 0
    if tenant_dir is not None and tenants_root is not None and tenant_dir.exists():
        local_files_deleted, local_bytes_deleted = _safe_purge_local_tree(tenant_dir, tenants_root)

    receipt = sign_erasure_receipt(
        receipt_id=uuid.uuid4(),
        tenant_id_sha256=compute_tenant_id_sha256(t_uuid),
        erased_at=_now_iso(),
        table_counts=table_counts,
        ledger_rows_anonymized=ledger_rows_anonymized,
        s3_objects_deleted=s3_deleted,
        local_files_deleted=local_files_deleted,
        local_bytes_deleted=local_bytes_deleted,
        ledger_policy=valid_policy,
        signing_secret=signing_secret,
    )
    if audit_store is not None:
        audit_store.record_receipt(receipt)
    return receipt


class ErasureAuditStore:
    """Durable SQLite WAL store persisting only non-PII ErasureReceipt certificates."""

    def __init__(self, path: Path | str) -> None:
        raw = Path(path)
        if raw.is_symlink():
            raise TenantErasureError(f"symlink audit path rejected: {raw}")
        if raw.suffix in (".sqlite3", ".db", ".sqlite"):
            if raw.parent.is_symlink():
                raise TenantErasureError(f"symlink audit parent directory rejected: {raw.parent}")
            raw.parent.mkdir(parents=True, exist_ok=True)
            self._db_path = raw.parent.resolve() / raw.name
        else:
            raw.mkdir(parents=True, exist_ok=True)
            self._db_path = raw.resolve() / "erasure_audit.sqlite3"
        if self._db_path.is_symlink():
            raise TenantErasureError("audit SQLite database file cannot be a symlink")
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self):
        if self._db_path.is_symlink():
            raise TenantErasureError("audit SQLite database file cannot be a symlink")
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS erasure_receipts (
                        receipt_id TEXT PRIMARY KEY,
                        tenant_id_sha256 TEXT NOT NULL,
                        erased_at TEXT NOT NULL,
                        ledger_policy TEXT NOT NULL,
                        ledger_rows_anonymized INTEGER NOT NULL,
                        s3_objects_deleted INTEGER NOT NULL,
                        local_files_deleted INTEGER NOT NULL,
                        local_bytes_deleted INTEGER NOT NULL,
                        table_counts_json TEXT NOT NULL,
                        hmac_sha256 TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS ix_erasure_receipts_tenant_sha
                    ON erasure_receipts (tenant_id_sha256, erased_at);
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> ErasureReceipt:
        return ErasureReceipt(
            receipt_id=row["receipt_id"],
            tenant_id_sha256=row["tenant_id_sha256"],
            erased_at=row["erased_at"],
            table_counts={str(k): int(v) for k, v in sorted(json.loads(row["table_counts_json"]).items())},
            ledger_rows_anonymized=int(row["ledger_rows_anonymized"]),
            s3_objects_deleted=int(row["s3_objects_deleted"]),
            local_files_deleted=int(row["local_files_deleted"]),
            local_bytes_deleted=int(row["local_bytes_deleted"]),
            ledger_policy=_validate_ledger_policy(row["ledger_policy"]),
            hmac_sha256=row["hmac_sha256"],
        )

    def record_receipt(self, receipt: ErasureReceipt) -> None:
        """Persist a signed ErasureReceipt into the WAL audit store."""
        if not isinstance(receipt, ErasureReceipt):
            raise TenantErasureError("receipt must be an ErasureReceipt instance")
        r_id = str(_norm_uuid(receipt.receipt_id, "receipt_id"))
        valid_policy = _validate_ledger_policy(receipt.ledger_policy)
        counts_json = json.dumps(
            {str(k): int(v) for k, v in sorted(receipt.table_counts.items())},
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO erasure_receipts (
                        receipt_id, tenant_id_sha256, erased_at, ledger_policy,
                        ledger_rows_anonymized, s3_objects_deleted,
                        local_files_deleted, local_bytes_deleted,
                        table_counts_json, hmac_sha256
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r_id,
                        receipt.tenant_id_sha256,
                        receipt.erased_at,
                        valid_policy,
                        int(receipt.ledger_rows_anonymized),
                        int(receipt.s3_objects_deleted),
                        int(receipt.local_files_deleted),
                        int(receipt.local_bytes_deleted),
                        counts_json,
                        receipt.hmac_sha256,
                    ),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_receipt(
        self,
        receipt_id: uuid.UUID | str,
        *,
        tenant_id: uuid.UUID | str | None = None,
    ) -> ErasureReceipt:
        """Fetch receipt by ID (and optional tenant_id match), raising strict 404 on miss."""
        r_id = str(_norm_uuid(receipt_id, "receipt_id"))
        expected_sha = compute_tenant_id_sha256(tenant_id) if tenant_id is not None else None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM erasure_receipts WHERE receipt_id = ?",
                (r_id,),
            ).fetchone()
        if row is None:
            raise TenantNotFoundError(f"erasure receipt {r_id} not found")
        if expected_sha is not None and row["tenant_id_sha256"] != expected_sha:
            raise TenantNotFoundError(f"erasure receipt {r_id} not found")
        return self._row_to_receipt(row)

    def find_receipts_for_tenant(self, tenant_id: uuid.UUID | str) -> list[ErasureReceipt]:
        """Look up receipts matching the one-way SHA-256 of tenant_id."""
        t_sha = compute_tenant_id_sha256(tenant_id)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM erasure_receipts
                WHERE tenant_id_sha256 = ?
                ORDER BY erased_at ASC, receipt_id ASC
                """,
                (t_sha,),
            ).fetchall()
        return [self._row_to_receipt(r) for r in rows]
