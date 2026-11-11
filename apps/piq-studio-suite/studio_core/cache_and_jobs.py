"""
Dependency-Addressed Cache, Per-Key Stampede Lock, LRU Cache Pruner, Atomic Writes,
Job Locks, Subprocess Timeout Runner, Explicit Mount Router & Global Resource Budget
(`studio_core/cache_and_jobs.py`, v2.2.0)
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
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
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

from .schemas import sha256_file, sha256_json

EXIT_OK = 0
EXIT_VALIDATION_OR_QA_FAILED = 2
EXIT_BLOCKED_DEPENDENCY = 3
EXIT_STORAGE_OR_LOCK_ERROR = 4
EXIT_AWAITING_PROXY_SIGNOFF = 5

TASK_STATUSES = frozenset(["succeeded", "failed", "skipped", "blocked", "degraded"])


class StorageError(RuntimeError):
    pass


class JobLockError(RuntimeError):
    pass


def run_media_subprocess(
    cmd: Sequence[str],
    timeout_sec: float = 180.0,
    check: bool = True,
    capture_output: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """
    Executes FFmpeg / FFprobe media subprocesses with a mandatory wall-clock timeout
    so stalled USB mounts or corrupt streams fail fast instead of hanging job locks.
    """
    try:
        return subprocess.run(
            list(cmd),
            capture_output=capture_output,
            text=text,
            check=check,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Media subprocess timed out after {timeout_sec:.1f}s: {' '.join(str(x) for x in cmd[:6])}..."
        ) from exc


def atomic_write_bytes(target: Path, data: bytes) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:10]}"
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
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:10]}{target.suffix}"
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
    Thread-safe, stampede-proof content- and dependency-addressed cache with LRU touch tracking
    and safe pruning that permanently protects paid `tts_segment` WAVs and `deliverables/`.
    """

    PROTECTED_STAGES_DEFAULT = ("tts_segment", "caption_alignment", "segment_word_alignment")

    def __init__(self, cache_root: Path):
        self.cache_root = cache_root
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.hits = 0
        self.misses = 0
        self._lock = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}

    @staticmethod
    def build_key(stage: str, key_material: Dict[str, Any]) -> str:
        return sha256_json({"stage": stage, **key_material})

    def _get_key_lock(self, stage: str, key: str) -> threading.Lock:
        composite = f"{stage}:{key}"
        with self._lock:
            lk = self._key_locks.get(composite)
            if lk is None:
                lk = threading.Lock()
                self._key_locks[composite] = lk
            return lk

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
        record_stats: bool = True,
    ) -> Optional[Path]:
        key = self.build_key(stage, key_material)
        art_p, rec_p = self._paths(stage, key, ext)
        if not (art_p.exists() and rec_p.exists()):
            if record_stats:
                with self._lock:
                    self.misses += 1
            return None
        try:
            rec = json.loads(rec_p.read_text(encoding="utf-8"))
            expected_sha = rec.get("artifact_sha256", "")
            if not expected_sha or sha256_file(art_p) != expected_sha:
                art_p.unlink(missing_ok=True)
                rec_p.unlink(missing_ok=True)
                if record_stats:
                    with self._lock:
                        self.misses += 1
                return None
            if integrity_fn is not None and not integrity_fn(art_p):
                art_p.unlink(missing_ok=True)
                rec_p.unlink(missing_ok=True)
                if record_stats:
                    with self._lock:
                        self.misses += 1
                return None
            try:
                os.utime(art_p, None)
            except OSError:
                pass
            if record_stats:
                with self._lock:
                    self.hits += 1
            return art_p
        except Exception:
            art_p.unlink(missing_ok=True)
            rec_p.unlink(missing_ok=True)
            if record_stats:
                with self._lock:
                    self.misses += 1
            return None

    def store_artifact(
        self,
        stage: str,
        key_material: Dict[str, Any],
        ext: str,
        producer_fn: Callable[[Path], None],
        integrity_fn: Optional[Callable[[Path], bool]] = None,
    ) -> Path:
        """Atomically writes an already-computed artifact into cache without mutating hit/miss counters."""
        key = self.build_key(stage, key_material)
        key_lock = self._get_key_lock(stage, key)
        with key_lock:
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
            return art_p

    def get_or_create(
        self,
        stage: str,
        key_material: Dict[str, Any],
        ext: str,
        producer_fn: Callable[[Path], None],
        integrity_fn: Optional[Callable[[Path], bool]] = None,
    ) -> tuple[Path, bool]:
        """
        Stampede-safe `get_or_create`: if N concurrent threads request the identical uncached key,
        `producer_fn` executes ONCE and the remaining N-1 threads wait and receive the verified cache hit.
        """
        key = self.build_key(stage, key_material)
        key_lock = self._get_key_lock(stage, key)
        with key_lock:
            hit = self.lookup(stage, key_material, ext, integrity_fn=integrity_fn, record_stats=True)
            if hit is not None:
                return hit, True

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

    def prune_lru(
        self,
        max_age_days: float = 14.0,
        max_bytes: Optional[int] = None,
        protected_stages: Sequence[str] = PROTECTED_STAGES_DEFAULT,
        clean_scratch: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Prunes unreferenced intermediate cache artifacts (`video_beat_segment`, `review_proxy`, etc.)
        older than `max_age_days` or exceeding `max_bytes`, while PERMANENTLY preserving `tts_segment`
        WAVs and word alignments (which cost API/compute time) and never touching `deliverables/`.
        """
        cutoff = time.time() - (max_age_days * 86400.0)
        protected_set = set(protected_stages)
        reclaimed_bytes = 0
        removed_files = 0
        preserved_protected = 0

        candidates: List[tuple[float, Path, List[Path], int]] = []
        if self.cache_root.exists():
            for stage_dir in sorted(self.cache_root.iterdir()):
                if not stage_dir.is_dir():
                    continue
                if stage_dir.name in protected_set:
                    preserved_protected += sum(
                        1 for f in stage_dir.iterdir()
                        if f.is_file() and not f.name.endswith((".receipt.json", ".stats.json"))
                    )
                    continue
                for f in stage_dir.iterdir():
                    if not f.is_file() or f.name.endswith((".receipt.json", ".boxes.json", ".stats.json")):
                        continue
                    st = f.stat()
                    companions = [
                        stage_dir / f"{f.stem}.receipt.json",
                        stage_dir / f"{f.stem}.boxes.json",
                        stage_dir / f"{f.stem}.stats.json",
                    ]
                    tot_sz = st.st_size + sum(c.stat().st_size for c in companions if c.exists())
                    candidates.append((st.st_mtime, f, companions, tot_sz))

        candidates.sort(key=lambda x: x[0])
        remaining_bytes = sum(x[3] for x in candidates)

        for mtime, art_f, comps, sz in candidates:
            over_age = mtime < cutoff
            over_cap = (max_bytes is not None) and (remaining_bytes > max_bytes)
            if over_age or over_cap:
                if not dry_run:
                    art_f.unlink(missing_ok=True)
                    for c in comps:
                        c.unlink(missing_ok=True)
                reclaimed_bytes += sz
                remaining_bytes -= sz
                removed_files += 1

        scratch_cleaned = 0
        scratch_parent = Path(tempfile.gettempdir()) / "studio_scratch"
        if clean_scratch and scratch_parent.exists():
            for child in scratch_parent.iterdir():
                if child.is_dir():
                    try:
                        if child.stat().st_mtime < cutoff:
                            if not dry_run:
                                shutil.rmtree(child, ignore_errors=True)
                            scratch_cleaned += 1
                    except OSError:
                        pass

        return {
            "cache_root": str(self.cache_root),
            "dry_run": dry_run,
            "max_age_days": max_age_days,
            "protected_stages": sorted(protected_set),
            "protected_entries_preserved": preserved_protected,
            "intermediate_entries_removed": removed_files,
            "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 2),
            "scratch_dirs_cleaned": scratch_cleaned,
        }


@dataclass
class TaskStepRecord:
    task_id: str
    status: str
    required: bool
    elapsed_sec: float
    cache_hit: bool = False
    attempts: int = 1
    output_path: str = ""
    output_sha256: str = ""
    detail: str = ""


class JobLedger:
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
        if self.can_resume_skip(task_id):
            prev = self.records[task_id]
            return TaskStepRecord(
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
    def __init__(self, cpu_count: Optional[int] = None, resolve_interactive_headroom: bool = True):
        cpus = max(1, cpu_count or (os.cpu_count() or 2))
        reserved = 2 if (resolve_interactive_headroom and cpus >= 8) else (1 if (resolve_interactive_headroom and cpus >= 4) else 0)
        usable_cpus = max(1, cpus - reserved)

        self.limits = {
            "network": min(4, max(2, usable_cpus)),
            "tts_synthesis": 2,
            "asr_alignment": max(1, min(3, usable_cpus // 2)),
            "cpu_processing": usable_cpus,
            "encode": max(1, min(4, usable_cpus // 2)),
            "ffmpeg_threads_per_encode": max(1, cpus // max(1, min(4, usable_cpus // 2))),
            "disk_io": 2,
        }
        self._semaphores = {k: threading.BoundedSemaphore(v) for k, v in self.limits.items()}

    @property
    def video_workers(self) -> int:
        return int(self.limits["encode"])

    @property
    def tts_workers(self) -> int:
        return int(self.limits["tts_synthesis"])

    @property
    def asr_workers(self) -> int:
        return int(self.limits["asr_alignment"])

    @contextmanager
    def acquire(self, pool_name: str) -> Iterator[None]:
        sem = self._semaphores[pool_name]
        sem.acquire()
        try:
            yield
        finally:
            sem.release()


_FFMPEG_VERSION_TAG_CACHE: Optional[str] = None


def get_ffmpeg_version_tag() -> str:
    global _FFMPEG_VERSION_TAG_CACHE
    if _FFMPEG_VERSION_TAG_CACHE is not None:
        return _FFMPEG_VERSION_TAG_CACHE
    try:
        out = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=4.0).stdout
        _FFMPEG_VERSION_TAG_CACHE = out.splitlines()[0].strip() if out else "ffmpeg_unknown"
    except Exception:
        _FFMPEG_VERSION_TAG_CACHE = "ffmpeg_unknown"
    return _FFMPEG_VERSION_TAG_CACHE
