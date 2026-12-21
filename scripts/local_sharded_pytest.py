"""Run the local pytest suite in parallel shards with per-shard Postgres, Redis, temp, and .env isolation.

Reuses scripts/gate_shards.py (`split_shards`, `read_junit`) so sharding matches the deterministic file-weight
balance used by scripts/modal_gate.py, while operating directly on the local working tree.

Usage:
    uv run python scripts/local_sharded_pytest.py [--shards N] [--fast] [--redis-port 6379]
    uv run python scripts/local_sharded_pytest.py --verify-collection
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate_shards import ShardResult, read_junit, split_shards  # noqa: E402

# Ambient VS_* vars preserved into shard subprocesses (non-secret runtime paths only).
ALLOWED_VS_ENV = frozenset({"VS_PLAYWRIGHT_MODULE", "VS_CHROMIUM_BIN", "VS_CHROMIUM_EXECUTABLE"})

# Unprefixed provider/secret env vars scrubbed so a developer's shell never leaks into offline tests.
SCRUBBED_PROVIDER_ENV = frozenset(
    {
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "REPLICATE_API_TOKEN",
        "FAL_KEY",
        "FAL_API_KEY",
        "PEXELS_API_KEY",
        "PIXABAY_API_KEY",
        "DEEPGRAM_API_KEY",
        "FISH_API_KEY",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "SENTRY_DSN",
        "POSTIZ_API_KEY",
    }
)

# Files matching any of these patterns execute real ffmpeg, Chromium, or Whisper workloads and are skipped in --fast.
_HEAVY_MEDIA_RE = re.compile(
    r"\bneeds_ffmpeg\b"
    r"|\bfaster_whisper\b"
    r"|\bWhisperModel\b"
    r"|def test_[^\n]*\bchromium\b"
    r"|usefixtures\([^)]*\bchromium\b"
)

FAST_MARKER_EXPR = "not live and not slow and not render"

_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _normalize_nodeid(nodeid: str) -> str:
    """Normalize random collection-time UUIDs inside parametrize IDs so two collections can be compared."""
    return _UUID_RE.sub("<uuid>", nodeid)


def checkout_id(root: Path = ROOT) -> str:
    """Short stable identifier for this checkout, matching tests/conftest.py's per-checkout DB naming."""
    return hashlib.sha1(str(root.resolve()).encode(), usedforsecurity=False).hexdigest()[:8]


def default_shards(ncpu: int | None = None) -> int:
    """Default local shard count: min(4, max(2, ncpu // 2))."""
    cpus = ncpu if ncpu is not None else (os.cpu_count() or 2)
    return min(4, max(2, cpus // 2))


def resolve_shard_count(cli_shards: int | None, env: Mapping[str, str] | None = None, ncpu: int | None = None) -> int:
    """Resolve shard count from --shards, else VS_GATE_SHARDS, else default_shards()."""
    if cli_shards is not None:
        if cli_shards < 1:
            raise ValueError("shards must be at least 1")
        return cli_shards
    source = os.environ if env is None else env
    raw = (source.get("VS_GATE_SHARDS") or "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise ValueError(f"VS_GATE_SHARDS must be a positive integer, got {raw!r}") from exc
        if parsed < 1:
            raise ValueError(f"VS_GATE_SHARDS must be at least 1, got {parsed}")
        return parsed
    return default_shards(ncpu)


def shard_db_name(checkout: str, index: int) -> str:
    """Isolated Postgres database name for shard `index` of this checkout."""
    return f"video_studio_gate_{checkout}_s{index}"


def shard_database_url(
    checkout: str,
    index: int,
    *,
    pg_host: str = "localhost",
    pg_port: int = 55432,
    pg_user: str = "video",
    pg_password: str = "video",  # noqa: S107 - local test Postgres container credential (matches compose.yaml)
) -> str:
    return f"postgresql+psycopg://{pg_user}:{pg_password}@{pg_host}:{pg_port}/{shard_db_name(checkout, index)}"


def shard_redis_db(checkout: str, index: int) -> int:
    """Isolated Redis logical DB index in 1..15 (DB 0 stays reserved for local dev/API)."""
    offset = int(checkout[:4], 16) % 15
    return ((offset + index) % 15) + 1


def shard_redis_url(
    checkout: str,
    index: int,
    *,
    redis_host: str = "127.0.0.1",
    redis_port: int = 6379,
    redis_password: str = "",
) -> str:
    db = shard_redis_db(checkout, index)
    auth = f":{redis_password}@" if redis_password else ""
    return f"redis://{auth}{redis_host}:{redis_port}/{db}"


def is_heavy_media_test_file(path: Path) -> bool:
    """Return True when a test file drives heavy ffmpeg, Chromium, or Whisper execution."""
    text = path.read_text(errors="ignore")
    return bool(_HEAVY_MEDIA_RE.search(text))


def discover_test_files(root: Path = ROOT, *, fast: bool = False) -> dict[str, int]:
    """Discover pytest test files under tests/ weighted by file size in bytes."""
    tests_dir = root / "tests"
    files: dict[str, int] = {}
    for path in sorted(tests_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        name = path.name
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        if fast and is_heavy_media_test_file(path):
            continue
        rel = path.relative_to(root).as_posix()
        files[rel] = max(path.stat().st_size, 1)
    return files


def build_shard_env(
    base_env: Mapping[str, str],
    *,
    db_url: str,
    redis_url: str,
    shard_tmp: Path,
) -> dict[str, str]:
    """Construct a clean, .env-isolated environment for one shard subprocess."""
    shard_tmp.mkdir(parents=True, exist_ok=True)
    env: dict[str, str] = {}
    for key, value in base_env.items():
        if key in SCRUBBED_PROVIDER_ENV:
            continue
        if key.startswith("VS_") and key not in ALLOWED_VS_ENV:
            continue
        env[key] = value
    env.update(
        {
            "VS_ENV_FILE": "/dev/null",
            "VS_TEST_DATABASE_URL": db_url,
            "VS_TEST_REDIS_URL": redis_url,
            "VS_REDIS_URL": redis_url,
            "VS_CLI_CONFIG": str(shard_tmp / "cli-config.json"),
            "VS_RESOLVE_LOCK_PATH": str(shard_tmp / "resolve.lock"),
            "TMPDIR": str(shard_tmp),
            "TEMP": str(shard_tmp),
            "TMP": str(shard_tmp),
            "PYTEST_ADDOPTS": "",
        }
    )
    return env


def pytest_command_for_shard(
    files: Sequence[str],
    junit_path: Path,
    *,
    python_exe: str = sys.executable,
    fast: bool = False,
    extra_args: Sequence[str] = (),
) -> list[str]:
    cmd = [
        python_exe,
        "-m",
        "pytest",
        "-q",
        "-rfE",
        "-p",
        "no:cacheprovider",
        f"--junitxml={junit_path}",
    ]
    if fast:
        cmd.extend(["-m", FAST_MARKER_EXPR])
    cmd.extend(extra_args)
    cmd.extend(files)
    return cmd


@dataclass
class ShardRun:
    index: int
    files: list[str]
    returncode: int
    result: ShardResult | None
    tail: str
    seconds: float
    db_name: str
    redis_db: int

    def ok(self, *, fast: bool = False) -> bool:
        if self.result is None:
            return False
        # Exit code 5 ("no tests collected") is acceptable only in --fast when every test in the shard
        # was filtered out by markers (e.g. a file where all tests carry @pytest.mark.render).
        rc_ok = self.returncode == 0 or (fast and self.returncode == 5)
        return rc_ok and self.result.ok


def _run_one_shard(
    *,
    index: int,
    files: list[str],
    root: Path,
    run_dir: Path,
    db_url: str,
    db_name: str,
    redis_url: str,
    redis_db: int,
    fast: bool,
    tail_chars: int,
    extra_args: Sequence[str],
    active_procs: set[subprocess.Popen[str]],
    proc_lock: threading.Lock,
) -> ShardRun:
    start = time.monotonic()
    shard_tmp = run_dir / f"shard-{index}-tmp"
    junit_path = run_dir / f"shard-{index}.xml"
    env = build_shard_env(os.environ, db_url=db_url, redis_url=redis_url, shard_tmp=shard_tmp)
    env["PYTHONUNBUFFERED"] = "1"
    cmd = pytest_command_for_shard(files, junit_path, fast=fast, extra_args=extra_args)
    log_path = run_dir / f"shard-{index}.log"
    with log_path.open("w", encoding="utf-8") as output_stream:
        proc = subprocess.Popen(
            cmd,
            cwd=root,
            env=env,
            stdout=output_stream,
            stderr=subprocess.STDOUT,
            text=True,
        )
        with proc_lock:
            active_procs.add(proc)
        try:
            proc.wait()
        finally:
            with proc_lock:
                active_procs.discard(proc)
    secs = time.monotonic() - start
    output = log_path.read_text(encoding="utf-8", errors="replace")
    xml_text = junit_path.read_text() if junit_path.exists() else ""
    result = read_junit(xml_text) if xml_text else None
    return ShardRun(
        index=index,
        files=files,
        returncode=proc.returncode,
        result=result,
        tail=output[-tail_chars:],
        seconds=secs,
        db_name=db_name,
        redis_db=redis_db,
    )


def cleanup_shard_databases(db_urls: Sequence[str]) -> None:
    """Best-effort drop of temporary per-shard Postgres databases created during the gate run."""
    if not db_urls:
        return
    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.engine import make_url
    except Exception:
        return
    first = make_url(db_urls[0])
    admin = create_engine(first.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            for raw_url in db_urls:
                db_name = make_url(raw_url).database
                if db_name and db_name.startswith("video_studio_gate_"):
                    conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
    except Exception:  # noqa: S110 - cleanup is best-effort and must not mask test results
        pass
    finally:
        admin.dispose()


def collect_nodeids(
    root: Path,
    files: Sequence[str] | None,
    *,
    fast: bool = False,
    python_exe: str = sys.executable,
) -> list[str]:
    """Collect pytest node IDs for the given files (or whole suite when files is None)."""
    with tempfile.TemporaryDirectory(prefix="vs-gate-collect-") as td:
        tmp = Path(td)
        checkout = checkout_id(root)
        env = build_shard_env(
            os.environ,
            db_url=shard_database_url(checkout, 0),
            redis_url=shard_redis_url(checkout, 0),
            shard_tmp=tmp,
        )
        cmd = [python_exe, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]
        if fast:
            cmd.extend(["-m", FAST_MARKER_EXPR])
        if files is not None:
            cmd.extend(files)
        proc = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, check=False)
        if proc.returncode not in (0, 5):
            raise RuntimeError(f"pytest --collect-only failed (rc={proc.returncode}):\n{proc.stdout}{proc.stderr}")
        return [line.strip() for line in proc.stdout.splitlines() if "::" in line]


def verify_collection_equivalence(
    root: Path, groups: Sequence[Sequence[str]], *, fast: bool = False
) -> tuple[bool, str]:
    """Prove that the union of shard node IDs equals serial collection and shards are pairwise disjoint."""
    serial = collect_nodeids(root, None, fast=fast)
    shard_lists: list[list[str]] = []
    with ThreadPoolExecutor(max_workers=len(groups)) as pool:
        futures = [pool.submit(collect_nodeids, root, g, fast=fast) for g in groups]
        for fut in futures:
            shard_lists.append(fut.result())
    flat = [node for group_nodes in shard_lists for node in group_nodes]
    duplicates = len(flat) - len(set(flat))
    serial_counts = Counter(_normalize_nodeid(n) for n in serial)
    shard_counts = Counter(_normalize_nodeid(n) for n in flat)
    missing = sorted((serial_counts - shard_counts).elements())
    extra = sorted((shard_counts - serial_counts).elements())
    ok = duplicates == 0 and not missing and not extra and len(serial) == len(flat)
    summary = (
        f"serial={len(serial)}, shards_total={len(flat)}, unique={len(set(flat))}, "
        f"duplicates={duplicates}, missing={len(missing)}, extra={len(extra)}"
    )
    if missing:
        summary += f"\nmissing sample: {missing[:10]}"
    if extra:
        summary += f"\nextra sample: {extra[:10]}"
    return ok, summary


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run local pytest suite in isolated parallel shards.")
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="Repository root containing tests/ (default: repo root)"
    )
    parser.add_argument(
        "--shards",
        type=int,
        default=None,
        help="Number of parallel shards (default: VS_GATE_SHARDS or min(4, max(2, ncpu//2)))",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Skip @pytest.mark.slow, @pytest.mark.render, and heavy ffmpeg/chromium/whisper files",
    )
    parser.add_argument("--pg-host", default="localhost")
    parser.add_argument("--pg-port", type=int, default=55432)
    parser.add_argument("--redis-host", default="127.0.0.1")
    parser.add_argument("--redis-port", type=int, default=6379)
    parser.add_argument("--redis-password", default="")
    parser.add_argument("--only", default="", help="Comma-separated test file paths to run instead of the full suite")
    parser.add_argument(
        "--evidence-dir",
        type=Path,
        default=os.environ.get("VS_GATE_EVIDENCE_DIR") or None,
        help="New directory outside the checkout for durable shard logs and JUnit reports",
    )
    parser.add_argument(
        "--verify-collection",
        action="store_true",
        help="Verify shard node IDs == serial collection without running tests",
    )
    parser.add_argument(
        "--keep-databases",
        action="store_true",
        help="Do not drop per-shard Postgres databases after completion",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=6000,
        help="Trailing output chars to display if a shard fails without a pytest summary",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    root = args.root.resolve()
    try:
        requested_shards = resolve_shard_count(args.shards)
    except ValueError as exc:
        print(f"local gate: {exc}", file=sys.stderr)
        return 2

    files = discover_test_files(root, fast=args.fast)
    wanted = [item.strip() for item in args.only.split(",") if item.strip()]
    if wanted:
        all_files = discover_test_files(root, fast=False)
        missing = [item for item in wanted if item not in all_files]
        if missing:
            print(f"local gate: --only names unknown test files: {', '.join(missing)}", file=sys.stderr)
            return 2
        files = {item: all_files[item] for item in wanted}

    if not files:
        print("local gate: no test files matched", file=sys.stderr)
        return 1

    groups = split_shards(files, min(requested_shards, len(files)))
    checkout = checkout_id(root)
    mode_label = "fast" if args.fast else "full"

    if args.verify_collection:
        ok, summary = verify_collection_equivalence(root, groups, fast=args.fast)
        print(f"== collection check ({mode_label}, {len(groups)} shards): {'OK' if ok else 'MISMATCH'} ({summary})")
        return 0 if ok else 1

    evidence_dir = args.evidence_dir.resolve() if args.evidence_dir else None
    if evidence_dir is not None:
        if evidence_dir == root or root in evidence_dir.parents:
            print("evidence directory must be outside the source checkout", file=sys.stderr)
            return 2
        try:
            evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        except FileExistsError:
            print("evidence directory exists; preserve it and choose a new path", file=sys.stderr)
            return 2

    started = time.monotonic()
    print(
        f"== local sharded pytest ({mode_label}): {len(files)} test files in {len(groups)} shards "
        f"(pg :{args.pg_port}, redis :{args.redis_port}, .env isolated)",
        flush=True,
    )

    run_dir = Path(tempfile.mkdtemp(prefix=f"vs-gate-{checkout}-"))
    print(f"== live shard logs: {run_dir}/shard-*.log", flush=True)
    db_urls: list[str] = []
    active_procs: set[subprocess.Popen[str]] = set()
    proc_lock = threading.Lock()
    interrupted = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        interrupted.set()
        with proc_lock:
            for proc in list(active_procs):
                try:
                    proc.terminate()
                except OSError:
                    pass

    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)

    runs: list[ShardRun] = []
    try:
        with ThreadPoolExecutor(max_workers=len(groups)) as pool:
            futures = []
            for idx, group in enumerate(groups):
                db_name = shard_db_name(checkout, idx)
                db_url = shard_database_url(checkout, idx, pg_host=args.pg_host, pg_port=args.pg_port)
                redis_db = shard_redis_db(checkout, idx)
                redis_url = shard_redis_url(
                    checkout,
                    idx,
                    redis_host=args.redis_host,
                    redis_port=args.redis_port,
                    redis_password=args.redis_password,
                )
                db_urls.append(db_url)
                futures.append(
                    pool.submit(
                        _run_one_shard,
                        index=idx,
                        files=group,
                        root=root,
                        run_dir=run_dir,
                        db_url=db_url,
                        db_name=db_name,
                        redis_url=redis_url,
                        redis_db=redis_db,
                        fast=args.fast,
                        tail_chars=args.tail,
                        extra_args=(),
                        active_procs=active_procs,
                        proc_lock=proc_lock,
                    )
                )
            for fut in as_completed(futures):
                run = fut.result()
                runs.append(run)
                res = run.result
                if res is None:
                    print(
                        f"== shard {run.index:>2}: NO REPORT (exit {run.returncode}, db={run.db_name}, "
                        f"redis=/{run.redis_db}, {run.seconds:.1f}s)\n{run.tail}",
                        flush=True,
                    )
                    continue
                good = run.ok(fast=args.fast)
                counts = (
                    f"{res.passed} passed, {res.failed} failed, {res.errors} errors, "
                    f"{res.skipped} skipped, {res.db_skips} db_skips"
                )
                verdict = "ok    " if good else "FAILED"
                print(
                    f"== shard {run.index:>2}: {verdict} {counts} "
                    f"({len(run.files)} files, db={run.db_name}, redis=/{run.redis_db}, {run.seconds:.1f}s)",
                    flush=True,
                )
                if res.db_skips:
                    print(f"   {res.db_skips} tests skipped because Postgres was not reachable", flush=True)
                if not good:
                    summary = [ln for ln in run.tail.splitlines() if ln.startswith(("FAILED ", "ERROR "))]
                    print("\n".join(f"   {ln}" for ln in summary) if summary else run.tail, flush=True)
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        if not args.keep_databases:
            cleanup_shard_databases(db_urls)
        if evidence_dir is not None:
            for pattern in ("shard-*.log", "shard-*.xml"):
                for report in run_dir.glob(pattern):
                    shutil.copy2(report, evidence_dir / report.name)
            print(f"== durable test reports: {evidence_dir}", flush=True)
        if interrupted.is_set() or len(runs) != len(groups) or any(not r.ok(fast=args.fast) for r in runs):
            print(f"== failure evidence retained: {run_dir}", flush=True)
        else:
            shutil.rmtree(run_dir, ignore_errors=True)

    runs.sort(key=lambda r: r.index)
    total_passed = sum(r.result.passed for r in runs if r.result)
    total_failed = sum(r.result.failed for r in runs if r.result)
    total_errors = sum(r.result.errors for r in runs if r.result)
    total_skipped = sum(r.result.skipped for r in runs if r.result)
    total_db_skips = sum(r.result.db_skips for r in runs if r.result)
    failed_tests = [name for r in runs if r.result for name in r.result.failures]
    bad_shards = sum(1 for r in runs if not r.ok(fast=args.fast))
    wall = time.monotonic() - started

    print(
        f"== totals: {total_passed} passed, {total_failed} failed, {total_errors} errors, "
        f"{total_skipped} skipped, {total_db_skips} db_skips; {len(groups)} shards; {wall:.1f}s wall",
        flush=True,
    )
    if failed_tests:
        print("== failed tests:", flush=True)
        for name in failed_tests:
            print(f"   {name}", flush=True)

    if interrupted.is_set():
        print("LOCAL SHARDED PYTEST INTERRUPTED", file=sys.stderr)
        return 130
    if bad_shards or total_failed or total_errors or total_db_skips:
        print(f"LOCAL SHARDED PYTEST FAILED: {bad_shards} of {len(groups)} shards failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
