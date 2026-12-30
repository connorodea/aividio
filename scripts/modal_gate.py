"""Run the gate's migration check and test suite on Modal instead of this machine.

scripts/gate.sh calls this with --remote, or by itself when the machine is overloaded. Lint, format and the
license check stay local (they take seconds). This script ships the committed tree except apps/ and legacy/,
runs `alembic upgrade head` + `alembic check` once against a fresh Postgres, and
runs the test files in parallel shards. Each container has its own Postgres and Redis, so no shard shares a
database or a port with another.

Usage: MODAL_PROFILE=connorodea uvx --from modal==1.4.3 modal run scripts/modal_gate.py [--shards 16] [--require-clean]
       [--only tests/test_render.py,tests/test_transitions.py]   (run only these files; prints full failure output)
No secrets are sent: the suite runs on the deterministic script and procedural media providers.
"""

import io
import pathlib
import shutil
import subprocess
import sys
import tarfile
import time

import modal

ROOT = pathlib.Path(__file__).resolve().parent.parent
PG_PORT = "55432"
TEST_DB = f"postgresql+psycopg://video:video@localhost:{PG_PORT}/video_studio_test"
MIG_DB = f"postgresql+psycopg://video:video@localhost:{PG_PORT}/video_studio_migcheck"
PATH = "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin"

PLAYWRIGHT_DIR = "/opt/playwright"
PLAYWRIGHT_BROWSERS = f"{PLAYWRIGHT_DIR}/browsers"
PLAYWRIGHT_MODULE = f"{PLAYWRIGHT_DIR}/node_modules/@playwright/test/index.mjs"

image = (
    # Same base as the Dockerfile, so ffmpeg is the same major version as production (Debian trixie ships 7.x;
    # the renderer uses 7.x syntax such as `-/filter_complex`, which bookworm's 5.1 rejects).
    modal.Image.from_registry("python:3.13-slim")
    # The Dockerfile's runtime deps (ffmpeg, espeak-ng, nodejs) plus what the gate needs around them: Postgres and
    # Redis to test against, and fontconfig + DejaVu so libass resolves a fallback font like the dev machines.
    .apt_install(
        "ffmpeg", "espeak-ng", "postgresql", "redis-server", "fontconfig", "fonts-dejavu-core", "git", "nodejs", "npm"
    )
    .pip_install("uv==0.11.7")
    .env(
        {
            "UV_PROJECT_ENVIRONMENT": "/opt/venv",
            "UV_LINK_MODE": "copy",
            "PATH": PATH,
            "TZ": "UTC",
            "PLAYWRIGHT_BROWSERS_PATH": PLAYWRIGHT_BROWSERS,
            "VS_PLAYWRIGHT_MODULE": PLAYWRIGHT_MODULE,
        }
    )
    .run_commands(
        f"mkdir -p {PLAYWRIGHT_DIR} && cd {PLAYWRIGHT_DIR} "
        "&& npm install --no-audit --no-fund @playwright/test@1.64.1 "
        "&& ./node_modules/.bin/playwright install --with-deps --only-shell chromium "
        f"&& chmod -R a+rX {PLAYWRIGHT_DIR} "
        "&& rm -rf /var/lib/apt/lists/* /root/.npm"
    )
    # Third-party dependencies are a cached layer keyed on the lock file. Each run still syncs against the
    # lock inside the shipped archive, so a lock change in the commit under test is what actually installs.
    .add_local_file(ROOT / "pyproject.toml", "/deps/pyproject.toml", copy=True)
    .add_local_file(ROOT / "uv.lock", "/deps/uv.lock", copy=True)
    .run_commands("cd /deps && uv sync --frozen --all-extras --no-install-project")
)
app = modal.App("video-studio-gate", image=image)


def _prepare(tree: bytes) -> None:
    """Unpack the commit, install the project, and start a private Postgres and Redis."""
    app_dir = pathlib.Path("/app")
    shutil.rmtree(app_dir, ignore_errors=True)
    app_dir.mkdir(exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tree)) as tar:
        tar.extractall(app_dir, filter="data")
    subprocess.run(["uv", "sync", "--frozen", "--all-extras", "-q"], cwd=app_dir, check=True)
    pg_bin = next(pathlib.Path("/usr/lib/postgresql").glob("*/bin"))
    data = "/var/lib/vsgate-pg"

    def as_pg(cmd: str) -> None:
        subprocess.run(["su", "postgres", "-c", cmd], check=True, capture_output=True)

    if not pathlib.Path(f"{data}/PG_VERSION").exists():
        subprocess.run(["install", "-d", "-o", "postgres", data, "/var/run/postgresql"], check=True)
        as_pg(f"{pg_bin}/initdb -D {data} -A trust -U postgres")
        as_pg(f"{pg_bin}/pg_ctl -D {data} -l {data}/log -o '-p {PG_PORT} -c fsync=off -c timezone=UTC' -w start")
        as_pg(f"psql -p {PG_PORT} -c \"CREATE ROLE video LOGIN SUPERUSER PASSWORD 'video'\"")
        as_pg(f"psql -p {PG_PORT} -c 'CREATE DATABASE video_studio_migcheck OWNER video'")
        subprocess.run(["redis-server", "--daemonize", "yes", "--save", ""], check=True, capture_output=True)
    else:
        as_pg(f"psql -p {PG_PORT} -c 'DROP DATABASE IF EXISTS video_studio_migcheck'")
        as_pg(f"psql -p {PG_PORT} -c 'CREATE DATABASE video_studio_migcheck OWNER video'")


def _env(**extra: str) -> dict[str, str]:
    return {
        "PATH": PATH,
        "TZ": "UTC",
        "HOME": "/root",
        "UV_PROJECT_ENVIRONMENT": "/opt/venv",
        "PLAYWRIGHT_BROWSERS_PATH": PLAYWRIGHT_BROWSERS,
        "VS_PLAYWRIGHT_MODULE": PLAYWRIGHT_MODULE,
        **extra,
    }


@app.function(cpu=2, memory=4096, timeout=1800, single_use_containers=True)
def check_migrations(tree: bytes) -> tuple[int, str]:
    _prepare(tree)
    log = ""
    for cmd in (["alembic", "upgrade", "head"], ["alembic", "check"]):
        r = subprocess.run(cmd, cwd="/app", env=_env(VS_DATABASE_URL=MIG_DB), capture_output=True, text=True)
        log += f"$ {' '.join(cmd)}\n{r.stdout}{r.stderr}"
        if r.returncode:
            return r.returncode, log[-4000:]
    return 0, log[-1000:]


@app.function(cpu=2, memory=4096, timeout=3600, single_use_containers=True)
def run_shard(index: int, files: list[str], tree: bytes, tail: int = 6000) -> tuple[int, int, str, str, float]:
    """Run one group of test files; returns (index, exit code, JUnit XML, output tail, seconds)."""
    start = time.monotonic()
    _prepare(tree)
    junit = f"/tmp/shard-{index}.xml"  # noqa: S108 - throwaway container
    r = subprocess.run(
        ["pytest", "-q", "-rfE", "-p", "no:cacheprovider", f"--junitxml={junit}", *files],
        cwd="/app",
        env=_env(VS_TEST_DATABASE_URL=TEST_DB),
        capture_output=True,
        text=True,
    )
    xml = pathlib.Path(junit).read_text() if pathlib.Path(junit).exists() else ""
    return index, r.returncode, xml, (r.stdout + r.stderr)[-tail:], time.monotonic() - start


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


@app.local_entrypoint()
def main(shards: int = 16, require_clean: bool = False, only: str = "") -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    from gate_shards import read_junit, split_shards

    started = time.monotonic()
    sha = _git("rev-parse", "HEAD")
    dirty = bool(_git("status", "--porcelain"))
    if dirty and require_clean:
        print("modal gate: the tree has uncommitted changes; commit them first (the status names one SHA)")
        sys.exit(2)
    note = " (uncommitted changes are NOT included)" if dirty else ""
    tree = subprocess.run(
        ["git", "archive", "--format=tar.gz", sha, "--", ".", ":(top,exclude)apps", ":(top,exclude)legacy"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    # `ls-tree -l` lists "<mode> blob <sha> <size>\t<path>": weigh each committed test file by its size.
    files: dict[str, int] = {}
    for line in _git("ls-tree", "-r", "-l", sha, "tests").splitlines():
        meta, path = line.split("\t", 1)
        name = pathlib.PurePosixPath(path).name
        if name.startswith("test_") and name.endswith(".py"):
            files[path] = int(meta.split()[3])
    wanted = [f.strip() for f in only.split(",") if f.strip()]
    if wanted:
        missing = [f for f in wanted if f not in files]
        if missing:
            print(f"modal gate: --only names files that are not committed test files: {', '.join(missing)}")
            sys.exit(2)
        files = {f: files[f] for f in wanted}
    groups = split_shards(files, min(shards, len(files)))
    tail = 200_000 if wanted else 6000
    print(f"== modal gate: {sha[:12]}{note}, {len(files)} test files in {len(groups)} shards")

    mig = check_migrations.spawn(tree.stdout)
    total = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    failed_tests: list[str] = []
    bad_shards = 0
    for index, rc, xml, tail_text, secs in run_shard.starmap((i, g, tree.stdout, tail) for i, g in enumerate(groups)):
        res = read_junit(xml) if xml else None
        if res is None:
            print(f"== shard {index:>2}: NO REPORT (exit {rc}, {secs:.0f}s)\n{tail_text}")
            bad_shards += 1
            continue
        for k in total:
            total[k] += getattr(res, k)
        failed_tests += res.failures
        good = res.ok and rc == 0
        counts = f"{res.passed} passed, {res.failed} failed, {res.errors} errors, {res.skipped} skipped"
        verdict = "ok    " if good else "FAILED"
        print(f"== shard {index:>2}: {verdict} {counts} ({len(groups[index])} files, {secs:.0f}s)")
        if res.db_skips:
            print(f"   {res.db_skips} tests skipped because Postgres was not reachable")
        if not good and wanted:
            bad_shards += 1
            print(tail_text)
        elif not good:
            bad_shards += 1
            # pytest's short summary (-rfE) names each failure with its first error line; show the raw tail
            # only when there is no summary, i.e. the shard crashed before pytest could report.
            summary = [ln for ln in tail_text.splitlines() if ln.startswith(("FAILED ", "ERROR "))]
            print("\n".join(f"   {ln}" for ln in summary) if summary else tail_text)

    mig_rc, mig_log = mig.get()
    print(f"== migrations: {'ok' if mig_rc == 0 else 'FAILED'}")
    if mig_rc:
        print(mig_log)
    wall = time.monotonic() - started
    print(
        f"== totals: {total['passed']} passed, {total['failed']} failed, {total['errors']} errors, "
        f"{total['skipped']} skipped; {len(groups)} shards; {wall:.0f}s wall"
    )
    if failed_tests:
        print("== failed tests:")
    for name in failed_tests:
        print(f"   {name}")
    if bad_shards or mig_rc:
        print(f"MODAL GATE FAILED: {bad_shards} of {len(groups)} shards, migrations {'ok' if not mig_rc else 'failed'}")
        sys.exit(1)
    print(f"MODAL GATE PASSED for {sha}")
