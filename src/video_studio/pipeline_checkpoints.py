"""Durable SQLite WAL stage checkpoints and resumable S3 uploads for paid pipelines.

Prevents duplicate LLM, TTS, image-generation, alignment, and FFmpeg render spend when a
downstream step or S3 artifact upload fails mid-job, while enforcing strict 404 tenant
isolation, SHA-256 blob verification, and O_NOFOLLOW symlink/path-traversal containment.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sqlite3
import stat
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from video_studio.objectstore import ObjectStore, object_key
from video_studio.storage import DOWNLOADABLE, available_downloads

PIPELINE_STAGES: tuple[str, ...] = (
    "research",
    "script",
    "narration",
    "visuals",
    "alignment",
    "render",
    "upload",
)
_STAGE_INDEX: dict[str, int] = {stage: idx for idx, stage in enumerate(PIPELINE_STAGES)}
_HASH_CHUNK_BYTES = 65536
StageStatus = Literal["completed", "failed", "superseded"]


class CheckpointError(ValueError):
    """Raised when a checkpoint input, artifact path, or file invariant is invalid."""

    status_code: int = 422


class CheckpointNotFoundError(CheckpointError):
    """Raised when a job or checkpoint does not exist or belongs to another tenant."""

    status_code: int = 404


@dataclass(frozen=True)
class ArtifactRecord:
    """Verified stage output artifact stored in the checkpoint blob directory."""

    rel_path: str
    blob_rel_path: str
    size_bytes: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "blob_rel_path": self.blob_rel_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class UploadedObjectRecord:
    """Per-file S3 upload completion entry persisted immediately after put_file."""

    name: str
    key: str
    sha256: str
    size_bytes: int
    uploaded_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "key": self.key,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "uploaded_at": self.uploaded_at,
        }


@dataclass(frozen=True)
class StageOutput:
    """Structured return payload from a stage execution callback."""

    artifacts: Sequence[str] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    provider_cost_usd: float | None = None


@dataclass(frozen=True)
class StageCheckpointRecord:
    """Persisted checkpoint state and provider-call idempotency ledger for one stage."""

    tenant_id: str
    job_id: str
    stage: str
    input_digest: str
    output_digest: str
    status: StageStatus
    provider_name: str
    provider_cost_usd: float
    total_billed_usd: float
    saved_cost_usd: float
    attempt_count: int
    executed_count: int
    reused_count: int
    upload_put_count: int
    upload_skip_count: int
    metadata: dict[str, Any]
    artifacts: dict[str, ArtifactRecord]
    uploaded_keys: dict[str, UploadedObjectRecord]
    last_error: str | None
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "stage": self.stage,
            "input_digest": self.input_digest,
            "output_digest": self.output_digest,
            "status": self.status,
            "provider_name": self.provider_name,
            "provider_cost_usd": self.provider_cost_usd,
            "total_billed_usd": self.total_billed_usd,
            "saved_cost_usd": self.saved_cost_usd,
            "attempt_count": self.attempt_count,
            "executed_count": self.executed_count,
            "reused_count": self.reused_count,
            "upload_put_count": self.upload_put_count,
            "upload_skip_count": self.upload_skip_count,
            "metadata": dict(self.metadata),
            "artifacts": {k: v.to_dict() for k, v in self.artifacts.items()},
            "uploaded_keys": {k: v.to_dict() for k, v in self.uploaded_keys.items()},
            "last_error": self.last_error,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class StageExecutionResult:
    """Outcome of run_or_reuse_stage indicating whether paid execution was skipped."""

    stage: str
    input_digest: str
    output_digest: str
    reused: bool
    provider_name: str
    billed_cost_usd: float
    saved_cost_usd: float
    metadata: dict[str, Any]
    artifact_paths: dict[str, Path]
    checkpoint: StageCheckpointRecord


@dataclass(frozen=True)
class UploadResumeResult:
    """Outcome of upload_with_checkpoint_resume for one job's downloadable outputs."""

    tenant_id: str
    job_id: str
    input_digest: str
    uploaded_keys: list[str]
    skipped_keys: list[str]
    all_remote_keys: dict[str, str]


@dataclass(frozen=True)
class JobExecutionSummary:
    """Aggregated cost, reuse, and upload telemetry across all stages of a job."""

    tenant_id: str
    job_id: str
    billed_usd: float
    saved_by_checkpoints_usd: float
    stages_executed: int
    stages_reused: int
    artifacts_uploaded: int
    artifacts_skipped_already_remote: int
    stages: tuple[StageCheckpointRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "billed_usd": self.billed_usd,
            "saved_by_checkpoints_usd": self.saved_by_checkpoints_usd,
            "stages_executed": self.stages_executed,
            "stages_reused": self.stages_reused,
            "artifacts_uploaded": self.artifacts_uploaded,
            "artifacts_skipped_already_remote": self.artifacts_skipped_already_remote,
            "stages": [s.to_dict() for s in self.stages],
        }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _norm_uuid(value: uuid.UUID | str, label: str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        raise CheckpointError(f"{label} must be a valid UUID")
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise CheckpointError(f"{label} must be a valid UUID") from exc


def _validate_stage(stage: str) -> str:
    if not isinstance(stage, str) or stage not in _STAGE_INDEX:
        raise CheckpointError(f"unknown pipeline stage: {stage!r}")
    return stage


def _validate_digest(digest: str, label: str = "input_digest") -> str:
    if not isinstance(digest, str) or len(digest) != 64:
        raise CheckpointError(f"{label} must be a 64-character hex SHA-256 digest")
    lowered = digest.lower()
    if any(ch not in "0123456789abcdef" for ch in lowered):
        raise CheckpointError(f"{label} must be a 64-character hex SHA-256 digest")
    return lowered


def _validate_cost(cost: float) -> float:
    if isinstance(cost, bool) or not isinstance(cost, int | float) or not math.isfinite(cost) or cost < 0.0:
        raise CheckpointError("provider_cost_usd must be a finite non-negative number")
    return round(float(cost), 6)


def _normalize_json_value(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CheckpointError("stage inputs and metadata cannot contain NaN or Infinity")
        return value
    if isinstance(value, uuid.UUID | Path | PurePosixPath):
        return str(value)
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise CheckpointError(f"mapping keys must be strings, got {type(k).__name__}")
            normalized[k] = _normalize_json_value(v)
        return dict(sorted(normalized.items()))
    if isinstance(value, list | tuple):
        return [_normalize_json_value(item) for item in value]
    raise CheckpointError(f"unsupported non-JSON value in stage payload: {type(value).__name__}")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    normalized = _normalize_json_value(payload)
    try:
        return json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise CheckpointError(f"failed to serialize canonical stage payload: {exc}") from exc


def compute_stage_digest(
    tenant_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
    stage: str,
    inputs: Mapping[str, Any],
    upstream_digests: Mapping[str, str] | None = None,
) -> str:
    """Compute a deterministic canonical-JSON SHA-256 over stage inputs and upstream digests."""
    t_uuid = _norm_uuid(tenant_id, "tenant_id")
    j_uuid = _norm_uuid(job_id, "job_id")
    valid_stage = _validate_stage(stage)
    if not isinstance(inputs, Mapping):
        raise CheckpointError("inputs must be a mapping")

    normalized_upstream: dict[str, str] = {}
    if upstream_digests is not None:
        if not isinstance(upstream_digests, Mapping):
            raise CheckpointError("upstream_digests must be a mapping")
        for up_stage, up_digest in upstream_digests.items():
            _validate_stage(up_stage)
            if up_stage == valid_stage:
                raise CheckpointError("stage cannot depend on its own digest")
            if not isinstance(up_digest, str) or not up_digest.strip():
                raise CheckpointError(f"upstream digest for {up_stage!r} must be a non-empty string")
            normalized_upstream[up_stage] = up_digest.strip()

    canonical = _canonical_json(
        {
            "tenant_id": str(t_uuid),
            "job_id": str(j_uuid),
            "stage": valid_stage,
            "inputs": inputs,
            "upstream_digests": dict(sorted(normalized_upstream.items())),
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_output_digest(
    input_digest: str,
    artifacts: Mapping[str, ArtifactRecord],
    metadata: Mapping[str, Any],
) -> str:
    canonical = _canonical_json(
        {
            "input_digest": input_digest,
            "artifacts": {rel: rec.sha256 for rel, rec in sorted(artifacts.items())},
            "metadata": metadata,
        }
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_rel_artifact_path(rel_path: str) -> str:
    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or "\\" in rel_path:
        raise CheckpointError(f"invalid relative artifact path: {rel_path!r}")
    if rel_path.startswith("/"):
        raise CheckpointError(f"artifact path must be relative: {rel_path!r}")
    pure = PurePosixPath(rel_path)
    if pure.is_absolute() or not pure.parts:
        raise CheckpointError(f"invalid relative artifact path: {rel_path!r}")
    for part in pure.parts:
        if part in ("", ".", ".."):
            raise CheckpointError(f"path traversal or empty segment rejected: {rel_path!r}")
    return pure.as_posix()


def _ensure_non_symlink_dir(path: Path, *, create: bool = False) -> Path:
    if path.is_symlink():
        raise CheckpointError(f"symlink directory rejected: {path}")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or not path.exists() or not path.is_dir():
        raise CheckpointError(f"expected regular directory: {path}")
    return path.resolve()


def _walk_contained_path(base_root: Path, rel_posix: str, *, create_parents: bool = False) -> Path:
    clean_rel = _validate_rel_artifact_path(rel_posix)
    parts = PurePosixPath(clean_rel).parts
    cur = base_root
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise CheckpointError(f"symlink parent component rejected: {cur}")
        if create_parents:
            cur.mkdir(exist_ok=True)
        elif not cur.exists() or not cur.is_dir():
            raise CheckpointError(f"missing parent directory for artifact: {clean_rel!r}")
        if not cur.resolve().is_relative_to(base_root):
            raise CheckpointError(f"parent path escaped root: {clean_rel!r}")
    leaf = cur / parts[-1]
    if leaf.is_symlink():
        raise CheckpointError(f"symlink artifact rejected: {clean_rel!r}")
    return leaf


def _open_regular_nofollow(path: Path, *, root: Path) -> tuple[int, os.stat_result]:
    if path.is_symlink():
        raise CheckpointError(f"symlink file rejected: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CheckpointError(f"cannot open regular artifact file {path.name!r}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CheckpointError(f"artifact is not a regular file: {path.name!r}")
        if not path.resolve().is_relative_to(root):
            raise CheckpointError(f"artifact escaped containment root: {path.name!r}")
    except Exception:
        os.close(fd)
        raise
    return fd, st


def _hash_regular_file(base_root: Path, rel_posix: str) -> tuple[Path, int, str]:
    target = _walk_contained_path(base_root, rel_posix, create_parents=False)
    fd, st = _open_regular_nofollow(target, root=base_root)
    hasher = hashlib.sha256()
    total_read = 0
    try:
        while True:
            chunk = os.read(fd, _HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total_read += len(chunk)
    finally:
        os.close(fd)
    if total_read != st.st_size:
        raise CheckpointError(f"concurrent modification while hashing {rel_posix!r}")
    return target, st.st_size, hasher.hexdigest()


def _atomic_copy_from_regular(src_path: Path, src_root: Path, dest_path: Path, dest_root: Path) -> None:
    if dest_path.is_symlink():
        raise CheckpointError(f"refusing to overwrite symlink destination: {dest_path}")
    src_fd, _ = _open_regular_nofollow(src_path, root=src_root)
    tmp_dest = dest_path.parent / f".{dest_path.name}.tmp.{uuid.uuid4().hex}"
    if tmp_dest.is_symlink():
        os.close(src_fd)
        raise CheckpointError(f"symlink temp file rejected: {tmp_dest}")
    out_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        out_fd = os.open(tmp_dest, out_flags, 0o644)
        try:
            while True:
                chunk = os.read(src_fd, _HASH_CHUNK_BYTES)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    written = os.write(out_fd, view)
                    view = view[written:]
            os.fsync(out_fd)
        finally:
            os.close(out_fd)
        if not tmp_dest.resolve().is_relative_to(dest_root):
            raise CheckpointError("temporary file escaped destination root")
        os.replace(tmp_dest, dest_path)
    except Exception:
        with suppress(OSError):
            tmp_dest.unlink()
        raise
    finally:
        os.close(src_fd)


def _materialize_blob(blob_path: Path, blobs_root: Path, work_root: Path, rel_posix: str) -> Path:
    dest = _walk_contained_path(work_root, rel_posix, create_parents=True)
    if dest.exists():
        if dest.is_symlink() or dest.is_dir():
            raise CheckpointError(f"destination is not a replaceable regular file: {rel_posix!r}")
        if dest.stat().st_ino == blob_path.stat().st_ino:
            return dest
        dest.unlink()
    try:
        os.link(blob_path, dest)
    except OSError:
        _atomic_copy_from_regular(blob_path, blobs_root, dest, work_root)
    return dest


def _discover_staging_artifacts(staging_root: Path) -> list[str]:
    discovered: list[str] = []
    for root_dir, dirnames, filenames in os.walk(staging_root, followlinks=False):
        cur_root = Path(root_dir)
        # Skip internal scratch subdirectories prefixed with '_' (e.g. _ffmpeg_scratch).
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            d_path = cur_root / d
            if d_path.is_symlink():
                raise CheckpointError(f"symlink directory produced in staging area: {d!r}")
            if not d.startswith("_"):
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            f_path = cur_root / fname
            if f_path.is_symlink():
                raise CheckpointError(f"symlink file produced in staging area: {fname!r}")
            rel = f_path.relative_to(staging_root).as_posix()
            discovered.append(_validate_rel_artifact_path(rel))
    return discovered


class PipelineCheckpointStore:
    """SQLite WAL checkpoint and provider-spend idempotency store scoped by tenant_id."""

    def __init__(self, store_root: Path | str) -> None:
        raw_root = Path(store_root)
        self._root = _ensure_non_symlink_dir(raw_root, create=True)
        self._blobs_root = _ensure_non_symlink_dir(self._root / "blobs", create=True)
        self._staging_root = _ensure_non_symlink_dir(self._root / "staging", create=True)
        self._db_path = self._root / "checkpoints.sqlite3"
        if self._db_path.is_symlink():
            raise CheckpointError("SQLite checkpoint database path cannot be a symlink")
        self._init_schema()

    @property
    def store_root(self) -> Path:
        return self._root

    @contextmanager
    def _connect(self):
        if self._db_path.is_symlink():
            raise CheckpointError("SQLite checkpoint database path cannot be a symlink")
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
                    CREATE TABLE IF NOT EXISTS job_owners (
                        job_id TEXT PRIMARY KEY,
                        tenant_id TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS stage_checkpoints (
                        tenant_id TEXT NOT NULL,
                        job_id TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        input_digest TEXT NOT NULL,
                        output_digest TEXT NOT NULL,
                        status TEXT NOT NULL,
                        provider_name TEXT NOT NULL,
                        provider_cost_usd REAL NOT NULL,
                        total_billed_usd REAL NOT NULL DEFAULT 0.0,
                        saved_cost_usd REAL NOT NULL DEFAULT 0.0,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        executed_count INTEGER NOT NULL DEFAULT 0,
                        reused_count INTEGER NOT NULL DEFAULT 0,
                        upload_put_count INTEGER NOT NULL DEFAULT 0,
                        upload_skip_count INTEGER NOT NULL DEFAULT 0,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        artifacts_json TEXT NOT NULL DEFAULT '{}',
                        uploaded_keys_json TEXT NOT NULL DEFAULT '{}',
                        last_error TEXT,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (tenant_id, job_id, stage),
                        FOREIGN KEY (job_id) REFERENCES job_owners(job_id) ON DELETE CASCADE
                    );
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _ensure_job_owner_tx(conn: sqlite3.Connection, tenant_uuid: uuid.UUID, job_uuid: uuid.UUID) -> None:
        row = conn.execute(
            "SELECT tenant_id FROM job_owners WHERE job_id = ?",
            (str(job_uuid),),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO job_owners (job_id, tenant_id, created_at) VALUES (?, ?, ?)",
                (str(job_uuid), str(tenant_uuid), _now_iso()),
            )
            return
        if row["tenant_id"] != str(tenant_uuid):
            raise CheckpointNotFoundError(f"job {job_uuid} not found")

    @staticmethod
    def _require_owned_job_tx(conn: sqlite3.Connection, tenant_uuid: uuid.UUID, job_uuid: uuid.UUID) -> None:
        row = conn.execute(
            "SELECT tenant_id FROM job_owners WHERE job_id = ?",
            (str(job_uuid),),
        ).fetchone()
        if row is None or row["tenant_id"] != str(tenant_uuid):
            raise CheckpointNotFoundError(f"job {job_uuid} not found")

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> StageCheckpointRecord:
        raw_artifacts = json.loads(row["artifacts_json"])
        artifacts = {
            rel: ArtifactRecord(
                rel_path=rel,
                blob_rel_path=entry["blob_rel_path"],
                size_bytes=int(entry["size_bytes"]),
                sha256=entry["sha256"],
            )
            for rel, entry in raw_artifacts.items()
        }
        raw_uploads = json.loads(row["uploaded_keys_json"])
        uploaded_keys = {
            name: UploadedObjectRecord(
                name=name,
                key=entry["key"],
                sha256=entry["sha256"],
                size_bytes=int(entry["size_bytes"]),
                uploaded_at=entry["uploaded_at"],
            )
            for name, entry in raw_uploads.items()
        }
        return StageCheckpointRecord(
            tenant_id=row["tenant_id"],
            job_id=row["job_id"],
            stage=row["stage"],
            input_digest=row["input_digest"],
            output_digest=row["output_digest"],
            status=row["status"],
            provider_name=row["provider_name"],
            provider_cost_usd=float(row["provider_cost_usd"]),
            total_billed_usd=float(row["total_billed_usd"]),
            saved_cost_usd=float(row["saved_cost_usd"]),
            attempt_count=int(row["attempt_count"]),
            executed_count=int(row["executed_count"]),
            reused_count=int(row["reused_count"]),
            upload_put_count=int(row["upload_put_count"]),
            upload_skip_count=int(row["upload_skip_count"]),
            metadata=json.loads(row["metadata_json"]),
            artifacts=artifacts,
            uploaded_keys=uploaded_keys,
            last_error=row["last_error"],
            updated_at=row["updated_at"],
        )

    def register_job(self, tenant_id: uuid.UUID | str, job_id: uuid.UUID | str) -> None:
        """Bind job_id to tenant_id (idempotent for same tenant; strict 404 on foreign job_id)."""
        t_uuid = _norm_uuid(tenant_id, "tenant_id")
        j_uuid = _norm_uuid(job_id, "job_id")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._ensure_job_owner_tx(conn, t_uuid, j_uuid)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_stage_checkpoint(
        self,
        tenant_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
        stage: str,
    ) -> StageCheckpointRecord:
        """Fetch one stage checkpoint, raising 404 if job/stage is missing or foreign."""
        t_uuid = _norm_uuid(tenant_id, "tenant_id")
        j_uuid = _norm_uuid(job_id, "job_id")
        valid_stage = _validate_stage(stage)
        with self._connect() as conn:
            self._require_owned_job_tx(conn, t_uuid, j_uuid)
            row = conn.execute(
                """
                SELECT * FROM stage_checkpoints
                WHERE tenant_id = ? AND job_id = ? AND stage = ?
                """,
                (str(t_uuid), str(j_uuid), valid_stage),
            ).fetchone()
            if row is None:
                raise CheckpointNotFoundError(f"checkpoint {valid_stage!r} for job {j_uuid} not found")
            return self._row_to_record(row)

    def list_job_checkpoints(
        self,
        tenant_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
    ) -> list[StageCheckpointRecord]:
        """Return all stage checkpoints for a job in canonical PIPELINE_STAGES order."""
        t_uuid = _norm_uuid(tenant_id, "tenant_id")
        j_uuid = _norm_uuid(job_id, "job_id")
        with self._connect() as conn:
            self._require_owned_job_tx(conn, t_uuid, j_uuid)
            rows = conn.execute(
                "SELECT * FROM stage_checkpoints WHERE tenant_id = ? AND job_id = ?",
                (str(t_uuid), str(j_uuid)),
            ).fetchall()
        records = [self._row_to_record(r) for r in rows]
        records.sort(key=lambda r: _STAGE_INDEX.get(r.stage, 999))
        return records

    def invalidate_downstream_stages(
        self,
        tenant_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
        from_stage: str,
        *,
        include_from_stage: bool = False,
    ) -> list[str]:
        """Mark checkpoints after from_stage (or from from_stage) as superseded."""
        t_uuid = _norm_uuid(tenant_id, "tenant_id")
        j_uuid = _norm_uuid(job_id, "job_id")
        valid_stage = _validate_stage(from_stage)
        pivot = _STAGE_INDEX[valid_stage]
        target_stages = [s for s, idx in _STAGE_INDEX.items() if (idx >= pivot if include_from_stage else idx > pivot)]
        if not target_stages:
            with self._connect() as conn:
                self._require_owned_job_tx(conn, t_uuid, j_uuid)
            return []

        target_set = frozenset(target_stages)
        invalidated: list[str] = []
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._require_owned_job_tx(conn, t_uuid, j_uuid)
                existing = conn.execute(
                    """
                    SELECT stage FROM stage_checkpoints
                    WHERE tenant_id = ? AND job_id = ? AND status = 'completed'
                    """,
                    (str(t_uuid), str(j_uuid)),
                ).fetchall()
                invalidated = sorted(
                    (r["stage"] for r in existing if r["stage"] in target_set),
                    key=lambda s: _STAGE_INDEX[s],
                )
                now = _now_iso()
                for target_stage in invalidated:
                    conn.execute(
                        """
                        UPDATE stage_checkpoints
                        SET status = 'superseded', updated_at = ?
                        WHERE tenant_id = ? AND job_id = ? AND status = 'completed' AND stage = ?
                        """,
                        (now, str(t_uuid), str(j_uuid), target_stage),
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return invalidated

    def purge_job_checkpoints(
        self,
        tenant_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
    ) -> int:
        """Delete all SQLite checkpoint rows and stored blobs for one owned job."""
        t_uuid = _norm_uuid(tenant_id, "tenant_id")
        j_uuid = _norm_uuid(job_id, "job_id")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                self._require_owned_job_tx(conn, t_uuid, j_uuid)
                cur = conn.execute(
                    "DELETE FROM stage_checkpoints WHERE tenant_id = ? AND job_id = ?",
                    (str(t_uuid), str(j_uuid)),
                )
                removed = cur.rowcount
                conn.execute(
                    "DELETE FROM job_owners WHERE job_id = ? AND tenant_id = ?",
                    (str(j_uuid), str(t_uuid)),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        job_blob_dir = self._blobs_root / str(t_uuid) / str(j_uuid)
        if job_blob_dir.exists() and not job_blob_dir.is_symlink():
            shutil.rmtree(job_blob_dir, ignore_errors=True)
        return removed

    def summarize_job_execution(
        self,
        tenant_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
    ) -> JobExecutionSummary:
        """Summarize actual spend, checkpoint savings, stage counts, and upload counts."""
        records = self.list_job_checkpoints(tenant_id, job_id)
        t_str = str(_norm_uuid(tenant_id, "tenant_id"))
        j_str = str(_norm_uuid(job_id, "job_id"))
        billed_usd = round(sum(r.total_billed_usd for r in records), 6)
        saved_usd = round(sum(r.saved_cost_usd for r in records), 6)
        stages_executed = sum(r.executed_count for r in records)
        stages_reused = sum(r.reused_count for r in records)
        artifacts_uploaded = sum(r.upload_put_count for r in records)
        artifacts_skipped = sum(r.upload_skip_count for r in records)
        return JobExecutionSummary(
            tenant_id=t_str,
            job_id=j_str,
            billed_usd=billed_usd,
            saved_by_checkpoints_usd=saved_usd,
            stages_executed=stages_executed,
            stages_reused=stages_reused,
            artifacts_uploaded=artifacts_uploaded,
            artifacts_skipped_already_remote=artifacts_skipped,
            stages=tuple(records),
        )

    def _verify_cached_artifacts(
        self,
        record: StageCheckpointRecord,
        expected_names: Sequence[str] | None,
    ) -> dict[str, Path] | None:
        if expected_names is not None and set(expected_names) != set(record.artifacts.keys()):
            return None
        verified_blobs: dict[str, Path] = {}
        for rel_path, art in record.artifacts.items():
            try:
                blob_rel = _validate_rel_artifact_path(art.blob_rel_path)
            except CheckpointError:
                return None
            if not blob_rel.startswith("blobs/"):
                return None
            sub_rel = blob_rel.removeprefix("blobs/")
            candidate = self._blobs_root / sub_rel
            if candidate.is_symlink():
                raise CheckpointError(f"symlink detected inside checkpoint blob store: {blob_rel!r}")
            if not candidate.exists() or not candidate.is_file():
                return None
            try:
                actual_path, actual_size, actual_sha = _hash_regular_file(self._blobs_root, sub_rel)
            except CheckpointError:
                return None
            if actual_size != art.size_bytes or actual_sha != art.sha256:
                return None
            verified_blobs[rel_path] = actual_path
        return verified_blobs

    def _promote_staged_artifact(
        self,
        *,
        tenant_uuid: uuid.UUID,
        job_uuid: uuid.UUID,
        stage: str,
        staging_root: Path,
        rel_path: str,
    ) -> tuple[ArtifactRecord, Path]:
        src_path, size_bytes, sha256 = _hash_regular_file(staging_root, rel_path)
        stage_blob_rel_dir = f"{tenant_uuid}/{job_uuid}/{stage}"
        _walk_contained_path(self._blobs_root, f"{stage_blob_rel_dir}/_placeholder", create_parents=True)
        blob_sub_rel = f"{stage_blob_rel_dir}/{sha256}.blob"
        final_blob = _walk_contained_path(self._blobs_root, blob_sub_rel, create_parents=True)
        _atomic_copy_from_regular(src_path, staging_root, final_blob, self._blobs_root)
        record = ArtifactRecord(
            rel_path=rel_path,
            blob_rel_path=f"blobs/{blob_sub_rel}",
            size_bytes=size_bytes,
            sha256=sha256,
        )
        return record, final_blob


def run_or_reuse_stage(
    checkpoint_store: PipelineCheckpointStore,
    *,
    tenant_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
    stage: str,
    input_digest: str,
    work_dir: Path,
    provider_name: str,
    provider_cost_usd: float,
    execute_fn: Callable[[Path], StageOutput | Mapping[str, Any] | None],
    artifact_names: Sequence[str] | None = None,
) -> StageExecutionResult:
    """Reuse a verified completed checkpoint or execute the stage once in an isolated dir."""
    t_uuid = _norm_uuid(tenant_id, "tenant_id")
    j_uuid = _norm_uuid(job_id, "job_id")
    valid_stage = _validate_stage(stage)
    valid_digest = _validate_digest(input_digest, "input_digest")
    base_cost = _validate_cost(provider_cost_usd)
    if not isinstance(provider_name, str) or not provider_name.strip():
        raise CheckpointError("provider_name must be a non-empty string")
    clean_provider = provider_name.strip()

    declared_names: list[str] | None = None
    if artifact_names is not None:
        declared_names = [_validate_rel_artifact_path(name) for name in artifact_names]

    work_root = _ensure_non_symlink_dir(Path(work_dir), create=True)

    with checkpoint_store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            checkpoint_store._ensure_job_owner_tx(conn, t_uuid, j_uuid)
            existing_row = conn.execute(
                """
                SELECT * FROM stage_checkpoints
                WHERE tenant_id = ? AND job_id = ? AND stage = ?
                """,
                (str(t_uuid), str(j_uuid), valid_stage),
            ).fetchone()
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    existing_rec = checkpoint_store._row_to_record(existing_row) if existing_row is not None else None

    # 1. Attempt verified zero-spend cache HIT
    if existing_rec is not None and existing_rec.status == "completed" and existing_rec.input_digest == valid_digest:
        verified_blobs = checkpoint_store._verify_cached_artifacts(existing_rec, declared_names)
        if verified_blobs is not None:
            materialized = {
                rel: _materialize_blob(
                    blob_path,
                    checkpoint_store._blobs_root,
                    work_root,
                    rel,
                )
                for rel, blob_path in verified_blobs.items()
            }
            with checkpoint_store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        """
                        SELECT * FROM stage_checkpoints
                        WHERE tenant_id = ? AND job_id = ? AND stage = ?
                        """,
                        (str(t_uuid), str(j_uuid), valid_stage),
                    ).fetchone()
                    assert row is not None
                    cur_rec = checkpoint_store._row_to_record(row)
                    saved_delta = cur_rec.provider_cost_usd
                    new_saved = round(cur_rec.saved_cost_usd + saved_delta, 6)
                    new_reused = cur_rec.reused_count + 1
                    conn.execute(
                        """
                        UPDATE stage_checkpoints
                        SET reused_count = ?, saved_cost_usd = ?, updated_at = ?
                        WHERE tenant_id = ? AND job_id = ? AND stage = ?
                        """,
                        (new_reused, new_saved, _now_iso(), str(t_uuid), str(j_uuid), valid_stage),
                    )
                    updated_row = conn.execute(
                        """
                        SELECT * FROM stage_checkpoints
                        WHERE tenant_id = ? AND job_id = ? AND stage = ?
                        """,
                        (str(t_uuid), str(j_uuid), valid_stage),
                    ).fetchone()
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
            assert updated_row is not None
            updated_rec = checkpoint_store._row_to_record(updated_row)
            return StageExecutionResult(
                stage=valid_stage,
                input_digest=valid_digest,
                output_digest=updated_rec.output_digest,
                reused=True,
                provider_name=updated_rec.provider_name,
                billed_cost_usd=0.0,
                saved_cost_usd=saved_delta,
                metadata=dict(updated_rec.metadata),
                artifact_paths=materialized,
                checkpoint=updated_rec,
            )

    # 2. Cache MISS or corrupted blob -> run execute_fn in isolated staging directory
    staging_dir = checkpoint_store._staging_root / f"{j_uuid}_{valid_stage}_{uuid.uuid4().hex}"
    staging_root = _ensure_non_symlink_dir(staging_dir, create=True)
    try:
        try:
            raw_out = execute_fn(staging_root)
        except CheckpointError:
            raise
        except Exception as exc:
            err_msg = str(exc)[:500]
            with checkpoint_store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    prev = conn.execute(
                        """
                        SELECT * FROM stage_checkpoints
                        WHERE tenant_id = ? AND job_id = ? AND stage = ?
                        """,
                        (str(t_uuid), str(j_uuid), valid_stage),
                    ).fetchone()
                    now = _now_iso()
                    if prev is None:
                        conn.execute(
                            """
                            INSERT INTO stage_checkpoints (
                                tenant_id, job_id, stage, input_digest, output_digest,
                                status, provider_name, provider_cost_usd,
                                total_billed_usd, saved_cost_usd,
                                attempt_count, executed_count, reused_count,
                                metadata_json, artifacts_json, uploaded_keys_json,
                                last_error, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 'failed', ?, ?, 0.0, 0.0, 1, 0, 0, '{}', '{}', '{}', ?, ?)
                            """,
                            (
                                str(t_uuid),
                                str(j_uuid),
                                valid_stage,
                                valid_digest,
                                "0" * 64,
                                clean_provider,
                                base_cost,
                                err_msg,
                                now,
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE stage_checkpoints
                            SET status = 'failed',
                                input_digest = ?,
                                attempt_count = attempt_count + 1,
                                last_error = ?,
                                updated_at = ?
                            WHERE tenant_id = ? AND job_id = ? AND stage = ?
                            """,
                            (valid_digest, err_msg, now, str(t_uuid), str(j_uuid), valid_stage),
                        )
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
            raise

        effective_cost = base_cost
        metadata_dict: dict[str, Any] = {}
        callback_names: list[str] = []
        if isinstance(raw_out, StageOutput):
            callback_names = [_validate_rel_artifact_path(a) for a in raw_out.artifacts]
            if not isinstance(raw_out.metadata, Mapping):
                raise CheckpointError("StageOutput.metadata must be a mapping")
            metadata_dict = _normalize_json_value(raw_out.metadata)
            if raw_out.provider_cost_usd is not None:
                effective_cost = _validate_cost(raw_out.provider_cost_usd)
        elif isinstance(raw_out, Mapping):
            metadata_dict = _normalize_json_value(raw_out)
        elif raw_out is not None:
            raise CheckpointError("execute_fn must return StageOutput, a mapping, or None")

        if declared_names is not None or callback_names:
            merged_names: list[str] = []
            for name in (*(declared_names or ()), *callback_names):
                if name not in merged_names:
                    merged_names.append(name)
        else:
            merged_names = _discover_staging_artifacts(staging_root)

        promoted_records: dict[str, ArtifactRecord] = {}
        promoted_blobs: dict[str, Path] = {}
        for rel_name in merged_names:
            art_rec, blob_path = checkpoint_store._promote_staged_artifact(
                tenant_uuid=t_uuid,
                job_uuid=j_uuid,
                stage=valid_stage,
                staging_root=staging_root,
                rel_path=rel_name,
            )
            promoted_records[rel_name] = art_rec
            promoted_blobs[rel_name] = blob_path

        materialized = {
            rel_name: _materialize_blob(
                blob_path,
                checkpoint_store._blobs_root,
                work_root,
                rel_name,
            )
            for rel_name, blob_path in promoted_blobs.items()
        }

        output_digest = _compute_output_digest(valid_digest, promoted_records, metadata_dict)
        metadata_json = _canonical_json(metadata_dict)
        artifacts_json = _canonical_json({k: v.to_dict() for k, v in promoted_records.items()})

        stage_idx = _STAGE_INDEX[valid_stage]
        downstream_stages = [s for s, idx in _STAGE_INDEX.items() if idx > stage_idx]

        with checkpoint_store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                prev = conn.execute(
                    """
                    SELECT * FROM stage_checkpoints
                    WHERE tenant_id = ? AND job_id = ? AND stage = ?
                    """,
                    (str(t_uuid), str(j_uuid), valid_stage),
                ).fetchone()
                now = _now_iso()
                if prev is None:
                    conn.execute(
                        """
                        INSERT INTO stage_checkpoints (
                            tenant_id, job_id, stage, input_digest, output_digest,
                            status, provider_name, provider_cost_usd,
                            total_billed_usd, saved_cost_usd,
                            attempt_count, executed_count, reused_count,
                            metadata_json, artifacts_json, uploaded_keys_json,
                            last_error, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, 0.0, 1, 1, 0, ?, ?, '{}', NULL, ?)
                        """,
                        (
                            str(t_uuid),
                            str(j_uuid),
                            valid_stage,
                            valid_digest,
                            output_digest,
                            clean_provider,
                            effective_cost,
                            effective_cost,
                            metadata_json,
                            artifacts_json,
                            now,
                        ),
                    )
                else:
                    new_billed = round(float(prev["total_billed_usd"]) + effective_cost, 6)
                    conn.execute(
                        """
                        UPDATE stage_checkpoints
                        SET input_digest = ?,
                            output_digest = ?,
                            status = 'completed',
                            provider_name = ?,
                            provider_cost_usd = ?,
                            total_billed_usd = ?,
                            attempt_count = attempt_count + 1,
                            executed_count = executed_count + 1,
                            metadata_json = ?,
                            artifacts_json = ?,
                            last_error = NULL,
                            updated_at = ?
                        WHERE tenant_id = ? AND job_id = ? AND stage = ?
                        """,
                        (
                            valid_digest,
                            output_digest,
                            clean_provider,
                            effective_cost,
                            new_billed,
                            metadata_json,
                            artifacts_json,
                            now,
                            str(t_uuid),
                            str(j_uuid),
                            valid_stage,
                        ),
                    )

                for ds in downstream_stages:
                    conn.execute(
                        """
                        UPDATE stage_checkpoints
                        SET status = 'superseded', updated_at = ?
                        WHERE tenant_id = ? AND job_id = ? AND status = 'completed' AND stage = ?
                        """,
                        (now, str(t_uuid), str(j_uuid), ds),
                    )

                saved_row = conn.execute(
                    """
                    SELECT * FROM stage_checkpoints
                    WHERE tenant_id = ? AND job_id = ? AND stage = ?
                    """,
                    (str(t_uuid), str(j_uuid), valid_stage),
                ).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        assert saved_row is not None
        final_rec = checkpoint_store._row_to_record(saved_row)
        return StageExecutionResult(
            stage=valid_stage,
            input_digest=valid_digest,
            output_digest=output_digest,
            reused=False,
            provider_name=clean_provider,
            billed_cost_usd=effective_cost,
            saved_cost_usd=0.0,
            metadata=metadata_dict,
            artifact_paths=materialized,
            checkpoint=final_rec,
        )
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def upload_with_checkpoint_resume(
    checkpoint_store: PipelineCheckpointStore,
    object_store: ObjectStore,
    *,
    tenant_id: uuid.UUID | str,
    job_id: uuid.UUID | str,
    job_output_dir: Path,
    only_existing: bool = False,
) -> UploadResumeResult:
    """Upload downloadable job artifacts with per-key WAL persistence and remote existence verification."""
    t_uuid = _norm_uuid(tenant_id, "tenant_id")
    j_uuid = _norm_uuid(job_id, "job_id")

    with checkpoint_store._connect() as conn:
        checkpoint_store._require_owned_job_tx(conn, t_uuid, j_uuid)

    out_root = _ensure_non_symlink_dir(Path(job_output_dir), create=False)

    # Reject any symlink for downloadable names immediately (even optional ones).
    for dl_name in DOWNLOADABLE:
        if (out_root / dl_name).is_symlink():
            raise CheckpointError(f"symlink downloadable file rejected: {dl_name!r}")

    candidate_names = available_downloads(out_root)
    if only_existing:
        target_names = [n for n in candidate_names if (out_root / n).exists()]
    else:
        target_names = candidate_names

    local_files: dict[str, tuple[Path, int, str]] = {}
    for name in target_names:
        local_files[name] = _hash_regular_file(out_root, name)

    upload_digest = compute_stage_digest(
        t_uuid,
        j_uuid,
        "upload",
        {"files": {name: sha for name, (_p, _sz, sha) in local_files.items()}},
    )

    with checkpoint_store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            checkpoint_store._require_owned_job_tx(conn, t_uuid, j_uuid)
            prev = conn.execute(
                """
                SELECT * FROM stage_checkpoints
                WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                """,
                (str(t_uuid), str(j_uuid)),
            ).fetchone()
            now = _now_iso()
            if prev is None:
                uploaded_ledger: dict[str, dict[str, Any]] = {}
                conn.execute(
                    """
                    INSERT INTO stage_checkpoints (
                        tenant_id, job_id, stage, input_digest, output_digest,
                        status, provider_name, provider_cost_usd,
                        total_billed_usd, saved_cost_usd,
                        attempt_count, executed_count, reused_count,
                        upload_put_count, upload_skip_count,
                        metadata_json, artifacts_json, uploaded_keys_json,
                        last_error, updated_at
                    ) VALUES (
                        ?, ?, 'upload', ?, ?, 'failed', 'objectstore',
                        0.0, 0.0, 0.0, 1, 0, 0, 0, 0, '{}', '{}', '{}', NULL, ?
                    )
                    """,
                    (str(t_uuid), str(j_uuid), upload_digest, "0" * 64, now),
                )
            else:
                uploaded_ledger = json.loads(prev["uploaded_keys_json"])
                conn.execute(
                    """
                    UPDATE stage_checkpoints
                    SET input_digest = ?,
                        status = 'failed',
                        attempt_count = attempt_count + 1,
                        updated_at = ?
                    WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                    """,
                    (upload_digest, now, str(t_uuid), str(j_uuid)),
                )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    uploaded_keys_now: list[str] = []
    skipped_keys_now: list[str] = []
    all_remote_keys: dict[str, str] = {}

    try:
        for name in target_names:
            key = object_key(t_uuid, j_uuid, name)
            content_type = DOWNLOADABLE[name]
            local_path, size_bytes, local_sha = local_files[name]
            prior = uploaded_ledger.get(name)

            if (
                isinstance(prior, Mapping)
                and prior.get("key") == key
                and prior.get("sha256") == local_sha
                and object_store.exists(key)
            ):
                skipped_keys_now.append(key)
                all_remote_keys[name] = key
                with checkpoint_store._connect() as conn:
                    conn.execute("BEGIN IMMEDIATE;")
                    try:
                        conn.execute(
                            """
                            UPDATE stage_checkpoints
                            SET upload_skip_count = upload_skip_count + 1,
                                updated_at = ?
                            WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                            """,
                            (_now_iso(), str(t_uuid), str(j_uuid)),
                        )
                        conn.execute("COMMIT;")
                    except Exception:
                        conn.execute("ROLLBACK;")
                        raise
                continue

            object_store.put_file(key, local_path, content_type)
            now_str = _now_iso()
            uploaded_ledger[name] = {
                "name": name,
                "key": key,
                "sha256": local_sha,
                "size_bytes": size_bytes,
                "uploaded_at": now_str,
            }
            ledger_json = _canonical_json(uploaded_ledger)
            with checkpoint_store._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    conn.execute(
                        """
                        UPDATE stage_checkpoints
                        SET uploaded_keys_json = ?,
                            upload_put_count = upload_put_count + 1,
                            updated_at = ?
                        WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                        """,
                        (ledger_json, now_str, str(t_uuid), str(j_uuid)),
                    )
                    conn.execute("COMMIT;")
                except Exception:
                    conn.execute("ROLLBACK;")
                    raise
            uploaded_keys_now.append(key)
            all_remote_keys[name] = key
    except Exception as exc:
        err_msg = str(exc)[:500]
        with checkpoint_store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    UPDATE stage_checkpoints
                    SET last_error = ?, updated_at = ?
                    WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                    """,
                    (err_msg, _now_iso(), str(t_uuid), str(j_uuid)),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        raise

    out_digest = hashlib.sha256(_canonical_json({"uploaded": uploaded_ledger}).encode("utf-8")).hexdigest()
    with checkpoint_store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            conn.execute(
                """
                UPDATE stage_checkpoints
                SET status = 'completed',
                    output_digest = ?,
                    last_error = NULL,
                    updated_at = ?
                WHERE tenant_id = ? AND job_id = ? AND stage = 'upload'
                """,
                (out_digest, _now_iso(), str(t_uuid), str(j_uuid)),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise

    return UploadResumeResult(
        tenant_id=str(t_uuid),
        job_id=str(j_uuid),
        input_digest=upload_digest,
        uploaded_keys=uploaded_keys_now,
        skipped_keys=skipped_keys_now,
        all_remote_keys=all_remote_keys,
    )
