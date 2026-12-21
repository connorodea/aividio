"""Require actual execution of the existing creative rendering acceptance tests.

Run on an isolated, dependency-installed checkout with test PostgreSQL and
Chromium: uv run --offline python scripts/creative_render_gate.py
The database fixture drops/recreates its target. Only the checkout-specific
database on an isolated local PostgreSQL instance (port 55432) is allowed.
Do not use a forwarded port or a production server. This is a targeted
prerequisite, not a replacement for scripts/gate.sh.
"""

import hashlib
import os
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

REQUIRED = (
    "tests/test_creative_exports.py::test_real_creative_png_and_jpeg_selected_frame",
    "tests/test_chart_render.py::test_chart_selected_png_matches_motion_samples",
    "tests/test_creative_motion_worker.py::test_real_creative_motion_two_pinned_cues",
    "tests/test_motion_audio_stage.py::test_stage_owned_ready_upload_and_cleanup",
    "tests/test_motion_audio_s3_stage.py::test_stage_s3_authorizes_before_get_and_cleans_up",
    "tests/test_motion_audio_prefix.py::test_worker_rejects_mp3_padding_before_capture",
)
PHASES = ("setup", "call", "teardown")


class UnsafeTestDatabase(ValueError):
    """The gate cannot safely hand this database target to pytest."""


def validate_test_database(root: Path, override: str | None) -> None:
    # Keep the name in sync with tests/conftest.py, which drops and recreates it.
    checkout = hashlib.sha1(str(root.resolve()).encode(), usedforsecurity=False).hexdigest()[:8]
    expected = f"video_studio_test_{checkout}"
    if override is None:
        return  # conftest supplies the checkout-specific local default.
    message = (
        f"Creative render gate refuses VS_TEST_DATABASE_URL: use the disposable database {expected} "
        "on local PostgreSQL port 55432, without URL query parameters."
    )
    try:
        url = make_url(override)
        safe = (
            url.drivername == "postgresql+psycopg"
            and url.host in {"localhost", "127.0.0.1", "::1"}
            and url.port == 55432
            and url.database == expected
            and bool(url.username)
            and not url.query
        )
    except (ArgumentError, ValueError, TypeError):
        # Never print the input URL or chain a parser error containing credentials.
        raise UnsafeTestDatabase(message) from None
    if not safe:
        raise UnsafeTestDatabase(message)


def validate_database_environment(root: Path) -> None:
    # libpq can use a service or numeric host address instead of the URL host.
    if any(os.environ.get(key) for key in ("PGHOSTADDR", "PGSERVICE")):
        raise UnsafeTestDatabase("Creative render gate refuses PGHOSTADDR or PGSERVICE; unset both.")
    validate_test_database(root, os.environ.get("VS_TEST_DATABASE_URL"))


class RequiredExecution:
    def __init__(self, nodeids: tuple[str, ...]):
        self.expected = Counter(nodeids)
        self.collected: Counter[str] = Counter()
        self.reports: Counter[tuple[str, str]] = Counter()
        self.unsuccessful: list[str] = []

    def pytest_collection_finish(self, session):
        self.collected = Counter(item.nodeid for item in session.items)

    def pytest_runtest_logreport(self, report):
        self.reports[report.nodeid, report.when] += 1
        if not report.passed or hasattr(report, "wasxfail"):
            self.unsuccessful.append(f"{report.nodeid} {report.when}: {report.outcome}")

    def pytest_sessionfinish(self, session, exitstatus):
        expected_reports = Counter((nodeid, phase) for nodeid in self.expected for phase in PHASES)
        if self.collected == self.expected and self.reports == expected_reports and not self.unsuccessful:
            return  # Preserve any nonzero pytest exit status (including collection errors).
        reporter = session.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line("Creative render gate: required tests did not all execute and pass.")
            for nodeid in sorted(self.expected.keys() | self.collected.keys()):
                if self.collected[nodeid] != self.expected[nodeid]:
                    reporter.write_line(f"  collection mismatch: {nodeid}")
            for nodeid, phase in sorted(expected_reports.keys() | self.reports.keys()):
                if self.reports[nodeid, phase] != expected_reports[nodeid, phase]:
                    reporter.write_line(f"  execution mismatch: {nodeid} {phase}")
            for reason in self.unsuccessful:
                reporter.write_line(f"  {reason}")
        if exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def run_required(nodeids: tuple[str, ...], root: Path) -> int:
    return int(
        pytest.main(
            ["-q", "-o", "addopts=", "-o", "xfail_strict=true", "-m", "not live", "--rootdir", str(root), *nodeids],
            plugins=[RequiredExecution(nodeids)],
        )
    )


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    if Path.cwd() != root:
        raise SystemExit("Run from the repository root.")
    try:
        validate_database_environment(root)
    except UnsafeTestDatabase as exc:
        raise SystemExit(str(exc)) from None
    raise SystemExit(run_required(REQUIRED, root))
