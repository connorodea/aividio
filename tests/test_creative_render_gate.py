"""Exercise the gate against real pytest sessions without requiring media or DB services."""

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("def test_required():\n    assert True\n", 0),
        ("def test_required():\n    assert False\n", 1),
        ("import pytest\ndef test_required():\n    pytest.skip('runtime missing')\n", 1),
        ("import pytest\n@pytest.mark.xfail\ndef test_required():\n    assert False\n", 1),
        ("import pytest\n@pytest.mark.xfail(strict=False)\ndef test_required():\n    pass\n", 1),
        ("import pytest\n@pytest.mark.live\ndef test_required():\n    pass\n", 5),
        (
            "import pytest\n@pytest.fixture\ndef dep():\n    yield\n    assert False\n"
            "def test_required(dep):\n    pass\n",
            1,
        ),
        ("def test_other():\n    pass\n", 4),
    ],
)
def test_required_execution(tmp_path, body, expected):
    (tmp_path / "test_sample.py").write_text(body)
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = live: live service test\n")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from scripts.creative_render_gate import run_required; "
            "raise SystemExit(run_required(('test_sample.py::test_required',), Path.cwd()))",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTEST_ADDOPTS": "", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == expected, proc.stdout + proc.stderr
    if expected:
        assert "required tests did not all execute and pass" in proc.stdout


def _database_name(root):
    checkout = hashlib.sha1(str(root.resolve()).encode(), usedforsecurity=False).hexdigest()[:8]
    return f"video_studio_test_{checkout}"


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_disposable_database_allowed(tmp_path, host):
    from scripts.creative_render_gate import validate_test_database

    validate_test_database(tmp_path, None)
    validate_test_database(tmp_path, f"postgresql+psycopg://video:fixture@{host}:55432/{_database_name(tmp_path)}")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "not a URL fixture-password",
        "postgresql+psycopg://video:fixture-password@db.example:55432/{name}",
        "postgresql+psycopg://video:fixture-password@localhost:5432/{name}",
        "postgresql+psycopg://video:fixture-password@localhost:55432/postgres",
        "postgresql+psycopg://video:fixture-password@localhost:55432/video_studio_test_other",
        "postgresql+psycopg://video:fixture-password@localhost:55432/{name}?host=db.example",
        "postgresql+psycopg://video:fixture-password@localhost:55432/{name}?dbname=postgres",
        "postgresql+psycopg://video:fixture-password@localhost:bad/{name}",
        "postgresql+psycopg://video:fixture-password@localhost/{name}",
        "postgresql+psycopg://localhost:55432/{name}",
        "postgresql://video:fixture-password@localhost:55432/{name}",
    ],
)
def test_unsafe_database_refused(tmp_path, url):
    from scripts.creative_render_gate import UnsafeTestDatabase, validate_test_database

    with pytest.raises(UnsafeTestDatabase, match="refuses VS_TEST_DATABASE_URL") as err:
        validate_test_database(tmp_path, url.format(name=_database_name(tmp_path)))
    assert "fixture-password" not in str(err.value)


@pytest.mark.parametrize("redirect", [None, "PGHOSTADDR", "PGSERVICE"])
def test_cli_refuses_before_loading_conftest(tmp_path, redirect):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copyfile(ROOT / "scripts/creative_render_gate.py", scripts / "creative_render_gate.py")
    (tmp_path / "conftest.py").write_text("raise AssertionError('conftest must not load')\n")
    env = {
        **os.environ,
        "VS_TEST_DATABASE_URL": "postgresql+psycopg://video:fixture-password@localhost:55432/postgres",
        "PYTEST_ADDOPTS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    for key in ("PGHOSTADDR", "PGSERVICE"):
        env.pop(key, None)
    if redirect:
        env[redirect] = "fixture-redirect"
        env["VS_TEST_DATABASE_URL"] = (
            f"postgresql+psycopg://video:fixture-password@localhost:55432/{_database_name(tmp_path)}"
        )
    proc = subprocess.run(
        [sys.executable, str(scripts / "creative_render_gate.py")],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 1
    assert ("refuses PGHOSTADDR or PGSERVICE" if redirect else "refuses VS_TEST_DATABASE_URL") in proc.stderr
    assert "fixture-password" not in proc.stderr
    assert "conftest must not load" not in proc.stdout + proc.stderr
