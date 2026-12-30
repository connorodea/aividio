"""Tests for local sharded gate execution (scripts/local_sharded_pytest.py, scripts/gate.sh, and VS_ENV_FILE)."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "local_sharded_pytest.py"
GATE_SH = ROOT / "scripts" / "gate.sh"

_spec = importlib.util.spec_from_file_location("local_sharded_pytest", SCRIPT)
assert _spec is not None and _spec.loader is not None
lsp = importlib.util.module_from_spec(_spec)
sys.modules["local_sharded_pytest"] = lsp
_spec.loader.exec_module(lsp)


def test_failed_shard_retains_complete_output_not_only_tail(monkeypatch, tmp_path):
    monkeypatch.setattr(
        lsp,
        "pytest_command_for_shard",
        lambda *args, **kwargs: [sys.executable, "-c", "print('full diagnostic evidence'); raise SystemExit(1)"],
    )
    run = lsp._run_one_shard(
        index=0,
        files=["tests/fixture.py"],
        root=tmp_path,
        run_dir=tmp_path,
        db_url="postgresql://unused",
        db_name="unused",
        redis_url="redis://127.0.0.1:6379/15",
        redis_db=15,
        fast=False,
        tail_chars=5,
        extra_args=(),
        active_procs=set(),
        proc_lock=threading.Lock(),
    )
    assert run.returncode == 1
    assert run.tail == "ence\n"
    assert (tmp_path / "shard-0.log").read_text() == "full diagnostic evidence\n"


def test_failed_gate_preserves_its_evidence_directory(monkeypatch, tmp_path):
    observed = []
    root = tmp_path / "source"
    root.mkdir()
    reports = tmp_path / "reports"
    monkeypatch.setattr(lsp, "discover_test_files", lambda *args, **kwargs: {"tests/fixture.py": 1})
    monkeypatch.setattr(lsp, "cleanup_shard_databases", lambda urls: None)

    def failed(**kwargs):
        path = kwargs["run_dir"] / "shard-0.log"
        path.write_text("retained failure")
        observed.append(path)
        return lsp.ShardRun(0, kwargs["files"], 1, None, "retained failure", 0.1, "unused", 15)

    monkeypatch.setattr(lsp, "_run_one_shard", failed)
    assert lsp.main(["--root", str(root), "--shards", "1", "--evidence-dir", str(reports)]) == 1
    assert observed[0].read_text() == "retained failure"
    assert (reports / "shard-0.log").read_text() == "retained failure"


def test_gate_refuses_to_overwrite_an_existing_evidence_directory(monkeypatch, tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    marker = reports / "prior-result"
    marker.write_text("preserve")
    monkeypatch.setattr(lsp, "discover_test_files", lambda *a, **kw: {"tests/fixture.py": 1})
    assert lsp.main(["--root", str(root), "--evidence-dir", str(reports)]) == 2
    assert marker.read_text() == "preserve"


def test_gate_rejects_evidence_under_the_source_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(lsp, "discover_test_files", lambda *a, **kw: {"tests/fixture.py": 1})
    reports = tmp_path / "reports"
    assert lsp.main(["--root", str(tmp_path), "--evidence-dir", str(reports)]) == 2
    assert not reports.exists()


def test_shard_progress_is_readable_before_the_child_finishes(monkeypatch, tmp_path):
    release = tmp_path / "release-child"
    code = (
        "import pathlib,time; print('live progress',flush=True); "
        f"p=pathlib.Path({str(release)!r}); "
        "\nwhile not p.exists(): time.sleep(0.01)"
    )
    monkeypatch.setattr(lsp, "pytest_command_for_shard", lambda *a, **kw: [sys.executable, "-c", code])
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            lsp._run_one_shard,
            index=0,
            files=[],
            root=tmp_path,
            run_dir=tmp_path,
            db_url="postgresql://unused",
            db_name="unused",
            redis_url="redis://127.0.0.1:6379/15",
            redis_db=15,
            fast=False,
            tail_chars=100,
            extra_args=(),
            active_procs=set(),
            proc_lock=threading.Lock(),
        )
        try:
            log = tmp_path / "shard-0.log"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if log.exists() and "live progress" in log.read_text():
                    break
                time.sleep(0.01)
            assert "live progress" in log.read_text()
            assert not future.done()
        finally:
            release.touch()
        assert future.result(timeout=5).returncode == 0


@pytest.mark.parametrize(
    ("ncpu", "expected"),
    [
        (1, 2),
        (2, 2),
        (4, 2),
        (6, 3),
        (8, 4),
        (10, 4),
        (16, 4),
        (32, 4),
    ],
)
def test_default_shards_matches_bounded_half_cpu_formula(ncpu: int, expected: int):
    assert lsp.default_shards(ncpu) == expected


def test_resolve_shard_count_precedence_and_validation():
    assert lsp.resolve_shard_count(3, {"VS_GATE_SHARDS": "6"}, ncpu=10) == 3
    assert lsp.resolve_shard_count(None, {"VS_GATE_SHARDS": "6"}, ncpu=10) == 6
    assert lsp.resolve_shard_count(None, {}, ncpu=10) == 4
    for bad in ("0", "-2", "abc"):
        with pytest.raises(ValueError):
            lsp.resolve_shard_count(None, {"VS_GATE_SHARDS": bad}, ncpu=10)
    with pytest.raises(ValueError):
        lsp.resolve_shard_count(0, {}, ncpu=10)


def test_shard_postgres_and_redis_isolation_are_distinct():
    co_a = lsp.checkout_id(Path("/tmp/worktree-a"))  # noqa: S108 - pure hash input
    co_b = lsp.checkout_id(Path("/tmp/worktree-b"))  # noqa: S108 - pure hash input
    assert co_a != co_b

    dbs = [lsp.shard_db_name(co_a, i) for i in range(4)]
    assert len(set(dbs)) == 4
    assert all(name.startswith(f"video_studio_gate_{co_a}_s") for name in dbs)
    assert lsp.shard_db_name(co_a, 0) != lsp.shard_db_name(co_b, 0)

    redis_dbs = [lsp.shard_redis_db(co_a, i) for i in range(15)]
    assert len(set(redis_dbs)) == 15
    assert set(redis_dbs) == set(range(1, 16))
    assert 0 not in redis_dbs

    url_plain = lsp.shard_redis_url(co_a, 0, redis_port=6379)
    assert url_plain == f"redis://127.0.0.1:6379/{redis_dbs[0]}"
    url_auth = lsp.shard_redis_url(co_a, 1, redis_port=56379, redis_password="secret")
    assert url_auth == f"redis://:secret@127.0.0.1:56379/{redis_dbs[1]}"


def test_build_shard_env_scrubs_leaked_provider_keys_and_isolates_paths(tmp_path: Path):
    dirty = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "VS_OPENROUTER_API_KEY": "sk-or-leaked",
        "VS_STRIPE_SECRET_KEY": "sk_live_leaked",
        "VS_ENV": "production",
        "VS_AGENT_ENABLED": "true",
        "OPENROUTER_API_KEY": "sk-or-unprefixed",
        "ANTHROPIC_API_KEY": "sk-ant-unprefixed",
        "REPLICATE_API_TOKEN": "r8_leaked",
        "VS_PLAYWRIGHT_MODULE": "/opt/playwright/index.mjs",
        "VS_CHROMIUM_BIN": "/opt/chromium",
    }
    shard_tmp = tmp_path / "shard-0"
    env = lsp.build_shard_env(
        dirty,
        db_url="postgresql+psycopg://video:video@localhost:55432/video_studio_gate_abcd1234_s0",
        redis_url="redis://127.0.0.1:6379/3",
        shard_tmp=shard_tmp,
    )
    assert shard_tmp.is_dir()
    assert env["VS_ENV_FILE"] == "/dev/null"
    assert env["VS_TEST_DATABASE_URL"].endswith("/video_studio_gate_abcd1234_s0")
    assert env["VS_TEST_REDIS_URL"] == "redis://127.0.0.1:6379/3"
    assert env["VS_REDIS_URL"] == "redis://127.0.0.1:6379/3"
    assert env["TMPDIR"] == str(shard_tmp)
    assert env["VS_CLI_CONFIG"] == str(shard_tmp / "cli-config.json")
    assert env["VS_RESOLVE_LOCK_PATH"] == str(shard_tmp / "resolve.lock")
    assert env["VS_PLAYWRIGHT_MODULE"] == "/opt/playwright/index.mjs"
    assert env["VS_CHROMIUM_BIN"] == "/opt/chromium"
    for secret in (
        "VS_OPENROUTER_API_KEY",
        "VS_STRIPE_SECRET_KEY",
        "VS_ENV",
        "VS_AGENT_ENABLED",
        "OPENROUTER_API_KEY",
        "ANTHROPIC_API_KEY",
        "REPLICATE_API_TOKEN",
    ):
        assert secret not in env


def test_settings_vs_env_file_blocks_live_dotenv_leak(tmp_path: Path):
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "\n".join(
            [
                "VS_OPENROUTER_API_KEY=sk-or-live-secret",
                "VS_ANTHROPIC_API_KEY=sk-ant-live-secret",
                "VS_STRIPE_SECRET_KEY=sk_test_dotenv_secret",
                "VS_FISH_API_KEY=fish-live-secret",
                "VS_AGENT_ENABLED=true",
            ]
        )
        + "\n"
    )
    clean_base = {k: v for k, v in os.environ.items() if not k.startswith("VS_")}
    clean_base["PYTHONPATH"] = str(ROOT / "src")

    # With VS_ENV_FILE=/dev/null, Settings() ignores .env in cwd, while explicit _env_file still works.
    code = (
        "import json\n"
        "from pathlib import Path\n"
        "from video_studio.config import Settings, get_settings\n"
        "get_settings.cache_clear()\n"
        "s = get_settings()\n"
        "explicit = Settings(_env_file=Path('.env'))\n"
        "print(json.dumps({\n"
        "    'isolated_openrouter': s.openrouter_api_key,\n"
        "    'isolated_anthropic': s.anthropic_api_key,\n"
        "    'isolated_stripe': s.stripe_secret_key,\n"
        "    'isolated_fish': s.fish_api_key,\n"
        "    'isolated_agent': s.agent_enabled,\n"
        "    'explicit_openrouter': explicit.openrouter_api_key,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env={**clean_base, "VS_ENV_FILE": "/dev/null"},
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    import json

    data = json.loads(proc.stdout)
    assert data["isolated_openrouter"] == ""
    assert data["isolated_anthropic"] == ""
    assert data["isolated_stripe"] == ""
    assert data["isolated_fish"] == ""
    assert data["isolated_agent"] is False
    assert data["explicit_openrouter"] == "sk-or-live-secret"

    # Without VS_ENV_FILE, normal development loading of .env still works unchanged.
    proc_default = subprocess.run(
        [sys.executable, "-c", "from video_studio.config import Settings; print(Settings().openrouter_api_key)"],
        cwd=tmp_path,
        env=clean_base,
        capture_output=True,
        text=True,
        check=True,
        timeout=300,
    )
    assert proc_default.stdout.strip() == "sk-or-live-secret"


def test_discover_test_files_full_vs_fast():
    full = lsp.discover_test_files(ROOT, fast=False)
    fast = lsp.discover_test_files(ROOT, fast=True)
    assert len(full) >= 300
    assert "tests/test_modal_gate.py" in full
    assert "tests/intel/test_profile.py" in full
    assert "tests/conftest.py" not in full
    assert len(fast) < len(full)
    # Fast mode keeps lightweight unit/config tests and skips heavy ffmpeg/chromium/whisper suites.
    assert "tests/test_modal_gate.py" in fast
    assert "tests/test_config_billing_urls.py" in fast
    assert "tests/test_cli_desktop.py" not in fast
    assert "tests/test_graphics_render.py" not in fast
    assert "tests/test_studio_whisper.py" not in fast


def test_shard_run_ok_enforces_zero_db_skips_and_rc():
    from gate_shards import ShardResult

    clean = lsp.ShardRun(0, ["tests/test_a.py"], 0, ShardResult(passed=10), "", 1.0, "db0", 1)
    assert clean.ok(fast=False)
    assert clean.ok(fast=True)

    db_skipped = lsp.ShardRun(
        0, ["tests/test_a.py"], 0, ShardResult(passed=9, skipped=1, db_skips=1), "", 1.0, "db0", 1
    )
    assert not db_skipped.ok(fast=False)
    assert not db_skipped.ok(fast=True)

    empty_rc5 = lsp.ShardRun(0, ["tests/test_a.py"], 5, ShardResult(), "", 1.0, "db0", 1)
    assert not empty_rc5.ok(fast=False)
    assert empty_rc5.ok(fast=True)


def test_gate_sh_refuses_fast_with_post_status_and_invalid_flags():
    proc = subprocess.run(
        ["bash", str(GATE_SH), "--fast", "--post-status"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode != 0
    assert "--fast" in proc.stderr and "--post-status" in proc.stderr

    proc_remote = subprocess.run(
        ["bash", str(GATE_SH), "--fast", "--remote"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc_remote.returncode != 0

    proc_env_remote = subprocess.run(
        ["bash", str(GATE_SH), "--fast"],
        cwd=ROOT,
        env={**os.environ, "VS_GATE_REMOTE": "1"},
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc_env_remote.returncode != 0

    for bad in ("0", "abc", "-1"):
        proc_shards = subprocess.run(
            ["bash", str(GATE_SH), "--shards", bad],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc_shards.returncode != 0


def test_gate_sh_defaults_remote_to_zero_and_has_host_redis_probe():
    text = GATE_SH.read_text()
    assert 'remote="${VS_GATE_REMOTE:-0}"' in text
    assert "vm.loadavg" not in text
    assert "/proc/loadavg" not in text
    assert "nc -z 127.0.0.1 6379" in text
    assert "nc -z 127.0.0.1 55432" in text
    assert "VS_ENV_FILE=/dev/null" in text
    assert "local_sharded_pytest.py" in text


def test_local_sharded_pytest_end_to_end_isolation_equivalence_and_gates(tmp_path: Path):
    """Exercise local_sharded_pytest.py end-to-end against a self-contained test tree with a live .env present."""
    (tmp_path / ".env").write_text(
        "VS_OPENROUTER_API_KEY=sk-or-dotenv-secret\nVS_STRIPE_SECRET_KEY=sk_live_dotenv_secret\nVS_ENV=production\n"
    )
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["tests"]\nmarkers = ["slow: slow", "render: render", "live: live"]\n'
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_alpha.py").write_text(
        "import os, pytest\n"
        "from video_studio.config import Settings\n"
        "def test_env_and_dotenv_isolated():\n"
        "    assert os.environ.get('VS_ENV_FILE') == '/dev/null'\n"
        "    assert 'VS_OPENROUTER_API_KEY' not in os.environ\n"
        "    assert 'OPENROUTER_API_KEY' not in os.environ\n"
        "    s = Settings()\n"
        "    assert s.openrouter_api_key == '' and s.stripe_secret_key == '' and s.vs_env == 'development'\n"
        "    assert 'video_studio_gate_' in os.environ['VS_TEST_DATABASE_URL']\n"
        "    assert os.environ['VS_REDIS_URL'].startswith('redis://127.0.0.1:6379/')\n"
        "    assert not os.environ['VS_REDIS_URL'].endswith('/0')\n"
        "@pytest.mark.slow\n"
        "def test_slow_case():\n"
        "    assert True\n"
    )
    (tests_dir / "test_beta.py").write_text(
        "import os\n"
        "def test_second_shard_isolated():\n"
        "    assert os.environ.get('VS_ENV_FILE') == '/dev/null'\n"
        "    assert os.environ['VS_TEST_REDIS_URL'] == os.environ['VS_REDIS_URL']\n"
    )
    (tests_dir / "test_heavy_ffmpeg.py").write_text("# needs_ffmpeg\ndef test_heavy_media():\n    assert True\n")

    poisoned_env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "VS_OPENROUTER_API_KEY": "sk-or-poison",
        "VS_ANTHROPIC_API_KEY": "sk-ant-poison",
        "VS_STRIPE_SECRET_KEY": "sk_live_poison",
        "OPENROUTER_API_KEY": "sk-or-poison-unprefixed",
    }

    # 1. Verify collection equivalence: union(2 shards) == serial collection (4 tests).
    verify = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--shards", "2", "--verify-collection"],
        cwd=tmp_path,
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert "OK" in verify.stdout and "serial=4, shards_total=4" in verify.stdout

    # 2. Full 2-shard run passes with .env + poisoned env vars and distinct DB/Redis isolation per shard.
    full = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--shards", "2", "--keep-databases"],
        cwd=tmp_path,
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert full.returncode == 0, full.stdout + full.stderr
    assert "== shard  0: ok" in full.stdout
    assert "== shard  1: ok" in full.stdout
    assert "4 passed, 0 failed, 0 errors, 0 skipped, 0 db_skips" in full.stdout

    # 3. Fast mode skips @pytest.mark.slow and needs_ffmpeg files (2 tests remain).
    fast = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--shards", "2", "--fast", "--keep-databases"],
        cwd=tmp_path,
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert fast.returncode == 0, fast.stdout + fast.stderr
    assert "2 passed, 0 failed, 0 errors, 0 skipped, 0 db_skips" in fast.stdout

    # 4. A shard with a PostgreSQL-unreachable skip fails the gate (db_skips > 0).
    (tests_dir / "test_db_skip.py").write_text(
        "import pytest\ndef test_needs_pg():\n    pytest.skip('PostgreSQL not reachable; start it')\n"
    )
    bad = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--shards", "2", "--keep-databases"],
        cwd=tmp_path,
        env=poisoned_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert bad.returncode == 1
    assert "1 db_skips" in bad.stdout


def test_gate_sh_service_probe_skips_docker_when_host_services_listen(tmp_path: Path):
    """When host Postgres :55432 and host Redis :6379 are reachable, gate.sh never invokes docker."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    # Stub nc to report both 55432 and 6379 listening, and docker to fail loudly if ever called.
    (fake_bin / "nc").write_text("#!/usr/bin/env bash\nexit 0\n")
    (fake_bin / "nc").chmod(0o755)
    (fake_bin / "docker").write_text("#!/usr/bin/env bash\necho 'DOCKER_WAS_CALLED' >&2\nexit 99\n")
    (fake_bin / "docker").chmod(0o755)

    # Extract the service-probe block from scripts/gate.sh and run it under the stubbed PATH.
    lines = GATE_SH.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if "pg_up=0" in ln)
    end = next(i for i, ln in enumerate(lines[start:], start) if ln.strip() == "fi" and i > start + 15)
    snippet = "\n".join(lines[start : end + 1]) + '\necho "REDIS_PORT=$redis_port"\n'
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", snippet],
        env={"PATH": f"{fake_bin}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "DOCKER_WAS_CALLED" not in proc.stderr
    assert "reusing postgres :55432 and redis :6379" in proc.stdout
    assert "REDIS_PORT=6379" in proc.stdout
