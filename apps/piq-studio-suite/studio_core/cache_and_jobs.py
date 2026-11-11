"""
Dependency-Addressed Cache, Atomic Writes, Job Locks, Explicit Mount Router &
Global Resource Budget (`studio_core/cache_and_jobs.py`)
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from .schemas import sha256_file, sha256_json

# Meaningful process exit codes
EXIT_OK = 0
EXIT_VALIDATION_OR_QA_FAILED = 2
EXIT_BLOCKED_DEPENDENCY = 3
EXIT_STORAGE_OR_LOCK_ERROR = 4

TASK_STATUSES = frozenset(["succeeded", "failed", "skipped", "blocked", "degraded"])


class StorageError(RuntimeError):
    pass


class JobLockError(RuntimeError):
    pass


def atomic_write_bytes(target: Path, data: bytes) -> str:
    """Writes bytes via unique sibling temp file + fsync + atomic os.replace; returns SHA-256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}"
    digest = hashlib.sha256(data).hexdigest()
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
        return digest
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_json(target: Path, payload: Any) -> str:
    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    return atomic_write_bytes(target, raw)


def atomic_produce_file(
    target: Path,
    producer_fn: Callable[[Path], None],
    validator_fn: Optional[Callable[[Path], bool]] = None,
) -> str:
    """
    Runs `producer_fn(unique_tmp_path)`, validates output is non-empty and passes `validator_fn`,
    fsyncs, and atomically promotes to `target`. Interrupted or invalid outputs never reach `target`.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:10]}{target.suffix}"
    try:
        producer_fn(tmp)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError(f"Atomic producer created missing or empty output for {target.name}")
        if validator_fn is not None and not validator_fn(tmp):
            raise RuntimeError(f"Atomic validator rejected candidate output for {target.name}")
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        digest = sha256_file(tmp)
        os.replace(tmp, target)
        return digest
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def per_job_lock(lock_path: Path, timeout_sec: float = 10.0) -> Iterator[Path]:
    """Exclusive per-job flock preventing concurrent clobbering of an episode workspace."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    deadline = time.monotonic() + timeout_sec
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps({"pid": os.getpid(), "acquired_epoch": time.time()}) + "\n")
                fh.flush()
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise JobLockError(f"Timed out waiting {timeout_sec:.1f}s for job lock {lock_path}")
                time.sleep(0.05)
        yield lock_path
    finally:
        if acquired:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


@dataclass
class StorageMountPlan:
    episode_id: str
    scratch_root: str
    durable_root: str
    external_drive_requested: str
    external_drive_connected: bool
    fallback_activated: bool
    free_scratch_gb: float
    free_durable_gb: float


class StorageRouter:
    """
    Resolves fast scratch storage vs durable asset/export storage ONCE per episode run,
    pins the choice in `episode_mount_lock.json` so roots never switch mid-episode,
    handles disconnected external drives or low disk space with explicit recoverable errors,
    and verifies SHA-256 checksums before updating references or cleaning intermediates.
    """

    def __init__(
        self,
        episode_id: str,
        workspace_root: Path,
        configured_external_root: Optional[Path] = None,
        min_free_gb: float = 0.25,
        require_external_drive: bool = False,
    ):
        self.episode_id = episode_id
        self.workspace_root = workspace_root.resolve()
        self.configured_external_root = configured_external_root
        self.min_free_gb = min_free_gb
        self.require_external_drive = require_external_drive
        self._plan: Optional[StorageMountPlan] = None

    def bind_episode_mounts(self) -> StorageMountPlan:
        if self._plan is not None:
            return self._plan

        lock_dir = self.workspace_root / ".mount_locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_file = lock_dir / f"{self.episode_id}_mount_lock.json"

        # If a mount lock already exists for this active episode, verify it is still accessible (never switch mid-episode!)
        if lock_file.exists():
            saved = StorageMountPlan(**json.loads(lock_file.read_text(encoding="utf-8")))
            dur_p = Path(saved.durable_root)
            scr_p = Path(saved.scratch_root)
            if not dur_p.exists() or not os.access(dur_p, os.W_OK):
                raise StorageError(
                    f"Active durable root '{dur_p}' disconnected mid-episode for '{self.episode_id}'. "
                    "Reconnect drive or clear mount lock cleanly before restarting."
                )
            scr_p.mkdir(parents=True, exist_ok=True)
            self._validate_free_space(scr_p, dur_p)
            self._plan = saved
            return saved

        ext_connected = False
        fallback_used = False
        ext_str = str(self.configured_external_root) if self.configured_external_root else ""

        if self.configured_external_root is not None:
            try:
                resolved_ext = self.configured_external_root.resolve()
                if resolved_ext.exists() and os.access(resolved_ext, os.W_OK):
                    probe = resolved_ext / f".mount_probe_{os.getpid()}"
                    probe.write_bytes(b"ok")
                    probe.unlink(missing_ok=True)
                    ext_connected = True
                    durable_base = resolved_ext / "studio_builds" / self.episode_id
                else:
                    if self.require_external_drive:
                        raise StorageError(f"Required external drive not mounted or unwritable: {self.configured_external_root}")
                    fallback_used = True
                    durable_base = self.workspace_root / "build_assets" / self.episode_id
            except OSError as exc:
                if self.require_external_drive:
                    raise StorageError(f"External drive unavailable ({self.configured_external_root}): {exc}") from exc
                fallback_used = True
                durable_base = self.workspace_root / "build_assets" / self.episode_id
        else:
            durable_base = self.workspace_root / "build_assets" / self.episode_id

        durable_base.mkdir(parents=True, exist_ok=True)

        # Prefer /tmp fast tmpfs scratch when writable and sufficient free space exists
        ws_tag = hashlib.sha256(str(self.workspace_root).encode()).hexdigest()[:10]
        tmp_root = Path(tempfile.gettempdir()) / "studio_scratch" / f"{ws_tag}_{self.episode_id}"
        try:
            tmp_root.mkdir(parents=True, exist_ok=True)
            scratch_base = tmp_root
        except OSError:
            scratch_base = durable_base / "_scratch"
            scratch_base.mkdir(parents=True, exist_ok=True)

        free_scr, free_dur = self._validate_free_space(scratch_base, durable_base)
        plan = StorageMountPlan(
            episode_id=self.episode_id,
            scratch_root=str(scratch_base),
            durable_root=str(durable_base),
            external_drive_requested=ext_str,
            external_drive_connected=ext_connected,
            fallback_activated=fallback_used,
            free_scratch_gb=free_scr,
            free_durable_gb=free_dur,
        )
        atomic_write_json(lock_file, asdict(plan))
        self._plan = plan
        return plan

    def _validate_free_space(self, scratch_p: Path, durable_p: Path) -> tuple[float, float]:
        scr_gb = round(shutil.disk_usage(scratch_p).free / (1024**3), 3)
        dur_gb = round(shutil.disk_usage(durable_p).free / (1024**3), 3)
        if scr_gb < self.min_free_gb:
            raise StorageError(f"Insufficient scratch disk space at {scratch_p}: {scr_gb} GiB < {self.min_free_gb} GiB")
        if dur_gb < self.min_free_gb:
            raise StorageError(f"Insufficient durable disk space at {durable_p}: {dur_gb} GiB < {self.min_free_gb} GiB")
        return scr_gb, dur_gb

    @staticmethod
    def verified_promote(src_file: Path, dst_file: Path, remove_src: bool = False) -> str:
        """Copies scratch file to durable destination, verifies SHA-256 match, then optionally cleans intermediate."""
        src_sha = sha256_file(src_file)

        def _copy(tmp_dst: Path) -> None:
            shutil.copy2(src_file, tmp_dst)

        dst_sha = atomic_produce_file(dst_file, _copy, validator_fn=lambda p: sha256_file(p) == src_sha)
        if dst_sha != src_sha:
            raise StorageError(f"Checksum mismatch promoting {src_file} -> {dst_file}")
        if remove_src and src_file.resolve() != dst_file.resolve():
            src_file.unlink(missing_ok=True)
        return dst_sha


class DependencyCache:
    """
    Content- and dependency-addressed artifact cache.
    Every entry stores both the artifact and a JSON receipt containing its exact
    input key payload and output file SHA-256. Corrupt or truncated artifacts are evicted automatically.
    """

    def __init__(self, cache_root: Path):
        self.cache_root = cache_root
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()

    @staticmethod
    def build_key(stage: str, key_material: Dict[str, Any]) -> str:
        return sha256_json({"stage": stage, **key_material})

    def _paths(self, stage: str, key: str, ext: str) -> tuple[Path, Path]:
        ext_clean = ext if ext.startswith(".") else f".{ext}"
        stage_dir = self.cache_root / stage
        stage_dir.mkdir(parents=True, exist_ok=True)
        return stage_dir / f"{key}{ext_clean}", stage_dir / f"{key}.receipt.json"

    def lookup(
        self,
        stage: str,
        key_material: Dict[str, Any],
        ext: str,
        integrity_fn: Optional[Callable[[Path], bool]] = None,
    ) -> Optional[Path]:
        key = self.build_key(stage, key_material)
        art_p, rec_p = self._paths(stage, key, ext)
        if not (art_p.exists() and rec_p.exists()):
            with self._lock:
                self.misses += 1
            return None
        try:
            rec = json.loads(rec_p.read_text(encoding="utf-8"))
            expected_sha = rec.get("artifact_sha256", "")
            if not expected_sha or sha256_file(art_p) != expected_sha:
                art_p.unlink(missing_ok=True)
                rec_p.unlink(missing_ok=True)
                with self._lock:
                    self.misses += 1
                return None
            if integrity_fn is not None and not integrity_fn(art_p):
                art_p.unlink(missing_ok=True)
                rec_p.unlink(missing_ok=True)
                with self._lock:
                    self.misses += 1
                return None
            with self._lock:
                self.hits += 1
            return art_p
        except Exception:
            art_p.unlink(missing_ok=True)
            rec_p.unlink(missing_ok=True)
            with self._lock:
                self.misses += 1
            return None

    def get_or_create(
        self,
        stage: str,
        key_material: Dict[str, Any],
        ext: str,
        producer_fn: Callable[[Path], None],
        integrity_fn: Optional[Callable[[Path], bool]] = None,
    ) -> tuple[Path, bool]:
        """Returns `(cached_artifact_path, was_cache_hit)`."""
        hit = self.lookup(stage, key_material, ext, integrity_fn=integrity_fn)
        if hit is not None:
            return hit, True

        key = self.build_key(stage, key_material)
        art_p, rec_p = self._paths(stage, key, ext)
        art_sha = atomic_produce_file(art_p, producer_fn, validator_fn=integrity_fn)
        atomic_write_json(
            rec_p,
            {
                "stage": stage,
                "cache_key": key,
                "artifact_path": str(art_p),
                "artifact_sha256": art_sha,
                "created_epoch": round(time.time(), 3),
                "key_material": key_material,
            },
        )
        return art_p, False

    def prune_stale_intermediates(
        self,
        max_age_days: float = 14.0,
        preserve_stages: Tuple[str, ...] = ("tts_segment", "caption_alignment"),
    ) -> Dict[str, Any]:
        """
        Prunes expired intermediate cache entries (such as old draft `video_beat_segment` or `review_proxy` files)
        while permanently preserving paid/expensive stages (`tts_segment`, `caption_alignment`).
        """
        cutoff = time.time() - (max_age_days * 86400.0)
        removed_files = 0
        reclaimed_bytes = 0
        if not self.cache_root.exists():
            return {"removed_files": 0, "reclaimed_mb": 0.0, "preserved_stages": list(preserve_stages)}

        for stage_dir in sorted(p for p in self.cache_root.iterdir() if p.is_dir()):
            if stage_dir.name in preserve_stages:
                continue
            for rec_p in list(stage_dir.glob("*.receipt.json")):
                try:
                    rec = json.loads(rec_p.read_text(encoding="utf-8"))
                    created = float(rec.get("created_epoch", rec_p.stat().st_mtime))
                    art_p = Path(rec.get("artifact_path", ""))
                except Exception:
                    created = 0.0
                    art_p = rec_p.with_suffix("")
                if created < cutoff:
                    for fp in (art_p, rec_p):
                        if fp.exists() and fp.is_file():
                            reclaimed_bytes += fp.stat().st_size
                            fp.unlink(missing_ok=True)
                            removed_files += 1
        return {
            "removed_files": removed_files,
            "reclaimed_mb": round(reclaimed_bytes / (1024.0 * 1024.0), 3),
            "preserved_stages": list(preserve_stages),
        }


@dataclass
class TaskStepRecord:
    task_id: str
    status: str  # succeeded | failed | skipped | blocked | degraded
    required: bool
    elapsed_sec: float
    cache_hit: bool = False
    attempts: int = 1
    output_path: str = ""
    output_sha256: str = ""
    detail: str = ""


class JobLedger:
    """Resumable per-episode task ledger with bounded retries and required-vs-optional failure isolation."""

    def __init__(self, ledger_path: Path):
        self.ledger_path = ledger_path
        self.records: Dict[str, TaskStepRecord] = {}
        self._lock = threading.Lock()
        if ledger_path.exists():
            try:
                raw = json.loads(ledger_path.read_text(encoding="utf-8"))
                for tid, r in (raw.get("tasks") or {}).items():
                    self.records[tid] = TaskStepRecord(**r)
            except Exception:
                self.records = {}

    def record(self, rec: TaskStepRecord) -> None:
        if rec.status not in TASK_STATUSES:
            raise ValueError(f"Invalid task status '{rec.status}'")
        with self._lock:
            self.records[rec.task_id] = rec
            atomic_write_json(
                self.ledger_path,
                {"updated_epoch": round(time.time(), 3), "tasks": {k: asdict(v) for k, v in self.records.items()}},
            )

    def can_resume_skip(self, task_id: str) -> bool:
        rec = self.records.get(task_id)
        if not rec or rec.status != "succeeded" or not rec.output_path:
            return False
        p = Path(rec.output_path)
        return p.exists() and (not rec.output_sha256 or sha256_file(p) == rec.output_sha256)

    def run_step(
        self,
        task_id: str,
        required: bool,
        fn: Callable[[], tuple[str, Optional[Path], bool, str]],
        max_retries: int = 2,
        backoff_sec: float = 0.15,
    ) -> TaskStepRecord:
        """
        Executes `fn() -> (status, output_path, cache_hit, detail)` with bounded retries.
        Propagates exceptions on `required=True`; records `failed` or `blocked` cleanly on optional derivatives
        without invalidating core deliverables!
        """
        if self.can_resume_skip(task_id):
            prev = self.records[task_id]
            skipped_rec = TaskStepRecord(
                task_id=task_id,
                status="skipped",
                required=required,
                elapsed_sec=0.0,
                cache_hit=True,
                attempts=0,
                output_path=prev.output_path,
                output_sha256=prev.output_sha256,
                detail="Resumed from verified prior job ledger state.",
            )
            return skipped_rec

        t0 = time.perf_counter()
        last_exc: Optional[Exception] = None
        for attempt in range(1, max_retries + 2):
            try:
                status, out_p, cache_hit, detail = fn()
                out_sha = sha256_file(out_p) if (out_p and out_p.exists() and out_p.is_file()) else ""
                rec = TaskStepRecord(
                    task_id=task_id,
                    status=status,
                    required=required,
                    elapsed_sec=round(time.perf_counter() - t0, 4),
                    cache_hit=cache_hit,
                    attempts=attempt,
                    output_path=str(out_p) if out_p else "",
                    output_sha256=out_sha,
                    detail=detail,
                )
                self.record(rec)
                if required and status in ("failed", "blocked"):
                    raise RuntimeError(f"Required step '{task_id}' {status}: {detail}")
                return rec
            except Exception as exc:
                last_exc = exc
                if attempt <= max_retries and "blocked" not in str(exc).lower():
                    time.sleep(backoff_sec * attempt)
                else:
                    break

        rec = TaskStepRecord(
            task_id=task_id,
            status="failed",
            required=required,
            elapsed_sec=round(time.perf_counter() - t0, 4),
            cache_hit=False,
            attempts=max_retries + 1,
            detail=f"{type(last_exc).__name__}: {last_exc}",
        )
        self.record(rec)
        if required and last_exc is not None:
            raise last_exc
        return rec


class GlobalResourceBudget:
    """
    Single global resource coordinator across network, synthesis, ASR, CPU processing,
    video encoding, and disk-heavy operations—preserving interactive headroom when Resolve is active.
    """

    def __init__(self, cpu_count: Optional[int] = None, resolve_interactive_headroom: bool = True):
        cpus = max(1, cpu_count or (os.cpu_count() or 2))
        reserved = 1 if (resolve_interactive_headroom and cpus >= 4) else 0
        usable_cpus = max(1, cpus - reserved)

        self.limits = {
            "network": min(4, max(2, usable_cpus)),
            "tts_synthesis": 2,
            "asr_alignment": max(1, usable_cpus // 2),
            "cpu_processing": usable_cpus,
            "encode": max(1, usable_cpus // 2),
            "ffmpeg_threads_per_encode": max(1, cpus // max(1, usable_cpus // 2)),
            "disk_io": 2,
        }
        self._semaphores = {k: threading.BoundedSemaphore(v) for k, v in self.limits.items()}

    @contextmanager
    def acquire(self, pool_name: str) -> Iterator[None]:
        sem = self._semaphores[pool_name]
        sem.acquire()
        try:
            yield
        finally:
            sem.release()


def get_ffmpeg_version_tag() -> str:
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=4.0).stdout
        return out.splitlines()[0].strip() if out else "ffmpeg_unknown"
    except Exception:
        return "ffmpeg_unknown"
